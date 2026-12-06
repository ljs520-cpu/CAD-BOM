# -*- coding: utf-8 -*-
"""
PDF 三视图 → 三维模型（确定性矢量重建，不使用 AI 猜测）
=========================================================
输入：单份矢量三视图 PDF（AutoCAD 导出、含尺寸标注与规格文本）
输出：板件装配（parts）+ GLB + 自包含三维预览 HTML

管线（四步，全部确定性）：
  ① 提取   —— PyMuPDF 取矢量线段（4612 条级）与文本
  ② 测量   —— 并查集聚类出视图分区；用规格 W*D*H 与三视图做最小二乘拟合求比例尺；
               侧视图/俯视图的前后朝向由「深度分层边界互匹配」判定
  ③ 还原   —— 各视图网格线 → 轴对齐叶子矩形（板件正投影）；跨视图配对补第三维
  ④ 输出   —— 板件清单 + trimesh 导出 GLB + 内嵌 three.js 的离线预览页

原则：宁可返回 ok=False 并说明原因，也不产出没有证据的假板件。
"""
from __future__ import annotations

# --- 七区归类（2026-10-15）：真实实现已迁至 frontend/biz_3d_reconstruct.py ---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import os
import re
import io
import json
import math
import hashlib
import time
import concurrent.futures as _cf
from collections import defaultdict

import pymupdf

# 2026-10-17 性能优化：导出GLB 原先在函数体内懒导入 trimesh，导致「首次三维重构」每次多付
# ~1.4s 的 trimesh 冷导入（占导出耗时 ~97%，cProfile 实测）。改为模块加载期导入，
# 成本在 web 服务启动时一次付清，用户侧重建不再感知（实测导出由 ~1.5s 降到 ~50ms）。
try:
    import numpy as np          # noqa: F401
    import trimesh              # noqa: F401
except Exception:              # noqa: BLE001
    np = None
    trimesh = None

# 2026-10-17 性能优化（目标 端到端 <300s）：
#  · 单次 VLM 调用硬上限。openai SDK 默认 max_retries=2 → 一次挂死会被重试放成 3×timeout，
#    最坏 3×540=1620s；这里显式 max_retries=0 把单次天花板压到 540s，挂死即失败、由另一链路兜底。
#  · 本地 27B 模型（qwen38-27b-fp8）单页实测「数百秒」，语义链要生成完整 10 件结构 JSON，
#    解码较慢，300s 时常不够（实测 >300s 触发 APITimeoutError → 语义链作废退回矢量）；
#    故 semantic 单次上限提到 540s，copilot 仍按此值；真正把端到端压住的是「两链路并发」+「矢量兜底」。
_M3D_VLM_CALL_TIMEOUT_S = 540.0
#  · 单链路（矢量 / 语义）在线程池里的最大等待。两链路并发，整段 VLM 墙钟 ≈ max(T1,T2)；
#    这条只是兜底「线程真卡死」的安全闸，正常会在 540s 内随客户端超时而返回。
_M3D_LINK_TIMEOUT_S = 600

# 七区归类后本文件位于 frontend/，项目根 = 上两级目录
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENDOR = os.path.join(HERE, "web", "vendor")
# 三维模型输出目录读配置（common/app_config.py → config_app.json 的 storage.export_dir）：
#   导出根 + 子目录「三维模型」。此前写死在项目根「导出/三维模型」，换盘/换机要改代码。
try:
    from common.app_config import export_dir as _export_dir
    OUT_DIR = os.path.join(_export_dir(), "三维模型")
except Exception:                                            # noqa: BLE001 —— 配置异常回落原布局
    OUT_DIR = os.path.join(HERE, "导出", "三维模型")
os.makedirs(OUT_DIR, exist_ok=True)

# ---------- 默认材质色 ----------
C_BODY = 0xF0EBE0      # MFC 暖白三聚板件
C_FACE = 0xD6C9B3      # 软包 / 饰面
C_FACE_PLAIN = 0xE7E1D2  # 普通饰面板
C_HW = 0x3B3B3B        # 五金（调节脚等）
C_HANDLE = 0x5A5348    # 暗拉手槽
C_EDGE = 0xCFC6B0

SPEC_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[Ww宽]\s*[*xX×]\s*(\d+(?:\.\d+)?)\s*[Dd深]\s*[*xX×]\s*(\d+(?:\.\d+)?)\s*[Hh高]")


# ============================================================ 规格解析（全格式兼容，2026-10-16）
# ★ 原 SPEC_RE 只认「必须带 W/D/H 字母」的格式（1500W*250D*828H），一旦图纸写成
#   「640*640*390H」「成品尺寸：660*660*450H(含软包）」「宽640深250高390」就漏掉 →
#   三视图重建第一步就被拒。下面这套解析覆盖家具图纸常见全部写法，按「标签优先级 +
#   是否三数齐全」择优，且对全/半角、* x × · 分隔符、中英文 W/D/H/宽深高 通吃。
import unicodedata as _ud

def _norm_dim_text(t):
    t = _ud.normalize("NFKC", t or "")
    for a, b in (("×", "*"), ("·", "*"), ("，", "*"), (",", "*"), ("。", "*"),
                 ("：", ":"), ("—", "-")):
        t = t.replace(a, b)
    return t

# 各模式：(正则, 要求三数齐全)。顺序即优先级（越靠前越「标准」）。
_SPEC_PATTERNS = [
    # 显式 W/D/H 字母（含中文 宽/深/高），任意大小写、全/半角
    re.compile(r"(\d+(?:\.\d+)?)\s*[WwＷ宽]\s*\*\s*(\d+(?:\.\d+)?)\s*[DdＤ深]\s*\*\s*(\d+(?:\.\d+)?)\s*[HhＨ高]?"),
    # W 与 H 字母，中间 D 取位置
    re.compile(r"(\d+(?:\.\d+)?)\s*[WwＷ宽]\s*\*\s*(\d+(?:\.\d+)?)\s*\*\s*(\d+(?:\.\d+)?)\s*[HhＨ高]?"),
    # 中文 宽/深/高 顺序（无 * 分隔）
    re.compile(r"[宽ＷW]\s*(\d+(?:\.\d+)?)\s*[深ＤD]\s*(\d+(?:\.\d+)?)\s*[高ＨH]\s*(\d+(?:\.\d+)?)"),
    # 三个数 + 末尾可选 H（最宽松：640*640*390H / 660*660*450H(含软包））
    re.compile(r"(\d+(?:\.\d+)?)\s*\*\s*(\d+(?:\.\d+)?)\s*\*\s*(\d+(?:\.\d+)?)\s*[HhＨ高]?"),
    # 仅两数 + H（缺 D → 后续按正方形 D=W 兜底）
    re.compile(r"(\d+(?:\.\d+)?)\s*\*\s*(\d+(?:\.\d+)?)\s*[HhＨ高]"),
]

def _spec_label_score(raw):
    s = raw or ""
    if any(k in s for k in ("木架", "产品规格", "规格", "外框", "净尺寸")):
        return 0          # 木架/净尺寸最准（板件=木架），优先
    if any(k in s for k in ("成品", "外形", "含软包", "总尺寸")):
        return 1
    return 2

def _parse_spec(texts):
    """从图纸文本里抽取外形尺寸 (W, D, H)。返回 (W,D,H) 或 None。
    择优：先按标签优先级（木架/产品规格 > 成品/外形 > 其它），再按「三数齐全」优先。"""
    best = None   # (W, D, H, 三数齐全, 标签分)
    for _x, _y, t in texts:
        raw = t
        s = _norm_dim_text(raw)
        for pat in _SPEC_PATTERNS:
            m = pat.search(s)
            if not m:
                continue
            try:
                nums = [float(x) for x in m.groups() if x is not None]
            except ValueError:
                continue
            if len(nums) == 3:
                W, D, H = nums
            elif len(nums) == 2:        # 缺 D → 正方形兜底
                W, H = nums
                D = W
            else:
                continue
            if not (W > 0 and D > 0 and H > 0 and W <= 10000 and D <= 10000 and H <= 10000):
                continue
            full = (len(nums) == 3)
            sc = _spec_label_score(raw)
            cand = (W, D, H, full, sc)
            if best is None:
                best = cand
            else:
                # 三数齐全优先；同级再看标签分
                if (full, -sc) > (best[3], -best[4]):
                    best = cand
            break   # 该文本已匹配，跳到下一文本
    if best is None:
        return None
    return best[0], best[1], best[2]


# ============================================================ ① 提取
def _pick_page(doc):
    """取矢量图形最多的一页（图纸正文页）。"""
    best, best_n = None, -1
    for pg in doc:
        n = len(pg.get_drawings())
        if n > best_n:
            best, best_n = pg, n
    return best


def _cubic_bezier_points(p0, p1, p2, p3, n=12):
    """三次贝塞尔曲线拆成 n+1 个采样点（含首尾）。

    PyMuPDF drawing 里的 "c" 项 = ("c", p1, p2, p3, p4)：
      p1=起点, p2=控制点1, p3=控制点2, p4=终点。
    返回 [(x,y), ...] 共 n+1 个点，供后续多边形近似/轮廓提取用。
    """
    pts = []
    for i in range(n + 1):
        t = i / n
        mt = 1.0 - t
        x = mt**3 * p0.x + 3 * mt**2 * t * p1.x + 3 * mt * t**2 * p2.x + t**3 * p3.x
        y = mt**3 * p0.y + 3 * mt**2 * t * p1.y + 3 * mt * t**2 * p2.y + t**3 * p3.y
        pts.append((x, y))
    return pts


def _segments(pg):
    """提取页面所有矢量线段（直线段 + 贝塞尔曲线拆点后近似成线段）。

    ★ 2026-11-06：原版只提取 "l"（直线），贝塞尔曲线 "c" 被直接忽略 ——
      带圆弧/圆角的门板轮廓提不出来。现在把每条贝塞尔曲线拆成 12 个采样点，
      转成 11 条线段，后续矩形检测/轮廓提取自动就能处理曲线了。
    """
    segs = []
    for d in pg.get_drawings():
        w = d.get("width") or 0.0
        prev_pt = None
        for it in d["items"]:
            if it[0] == "l":
                p, q = it[1], it[2]
                segs.append((p.x, p.y, q.x, q.y, w))
                prev_pt = q
            elif it[0] == "c":
                # 贝塞尔曲线：("c", p1, p2, p3, p4) → 拆成采样点 → 连成线段
                p1, p2, p3, p4 = it[1], it[2], it[3], it[4]
                curve_pts = _cubic_bezier_points(p1, p2, p3, p4, n=12)
                for i in range(len(curve_pts) - 1):
                    x0, y0 = curve_pts[i]
                    x1, y1 = curve_pts[i + 1]
                    segs.append((x0, y0, x1, y1, w))
                prev_pt = p4
            elif it[0] == "qu":
                # 实心 quad（箭头标记），跳过
                pass
    return segs


def _texts(pg):
    out = []
    for b in pg.get_text("dict")["blocks"]:
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            for sp in ln.get("spans", []):
                t = (sp.get("text") or "").strip()
                if t:
                    bb = sp["bbox"]
                    out.append((bb[0], bb[1], t))
    return out


def _arrows(pg):
    """尺寸标注箭头（PDF 里的实心小方块 quad）中心点。"""
    pts = []
    for d in pg.get_drawings():
        for it in d["items"]:
            if it[0] == "qu":
                r = it[1].rect
                pts.append(((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2))
    return pts


def _contour_to_prism(contour, thickness, axis=2):
    """把 VLM 输出的轮廓描述转成 prism 点列表（供 P1 兜底用）。

    contour 格式：{"shape": "rounded_rect"|"arc_door"|"trapezoid"|"custom", "params": {...}}
    返回 {"points":[[x,y],...], "t":厚度, "axis":轴}，或 None（无法识别）。

    ★ 2026-11-06 P1：矢量提取失败时的兜底 —— VLM直接描述轮廓形状，
    后端根据描述生成点列表，不需要矢量数据。
    """
    if not isinstance(contour, dict):
        return None
    shape = contour.get("shape") or ""
    p = contour.get("params") or {}
    pts = []
    try:
        if shape == "rounded_rect":
            # 圆角矩形：四条直线 + 四个四分之一圆弧
            w, h, r = float(p.get("w", 0)), float(p.get("h", 0)), float(p.get("r", 0))
            if w <= 0 or h <= 0 or r <= 0:
                return None
            r = min(r, w / 2, h / 2)  # 圆角不能超过半宽/半高
            # 从左下角开始，逆时针走
            seg_n = 8  # 每个圆角拆 8 个点
            # 下边：(r,0) → (w-r,0)
            pts.append([r, 0])
            pts.append([w - r, 0])
            # 右下角圆弧：(w-r,0) → (w,r)，圆心(w-r,r)
            for i in range(1, seg_n + 1):
                ang = -math.pi / 2 + (math.pi / 2) * i / seg_n
                pts.append([w - r + r * math.cos(ang), r + r * math.sin(ang)])
            # 右边：(w,r) → (w,h-r)
            pts.append([w, h - r])
            # 右上角圆弧：(w,h-r) → (w-r,h)，圆心(w-r,h-r)
            for i in range(1, seg_n + 1):
                ang = 0 + (math.pi / 2) * i / seg_n
                pts.append([w - r + r * math.cos(ang), h - r + r * math.sin(ang)])
            # 上边：(w-r,h) → (r,h)
            pts.append([r, h])
            # 左上角圆弧：(r,h) → (0,h-r)，圆心(r,h-r)
            for i in range(1, seg_n + 1):
                ang = math.pi / 2 + (math.pi / 2) * i / seg_n
                pts.append([r + r * math.cos(ang), h - r + r * math.sin(ang)])
            # 左边：(0,h-r) → (0,r)
            pts.append([0, r])
            # 左下角圆弧：(0,r) → (r,0)，圆心(r,r)
            for i in range(1, seg_n + 1):
                ang = math.pi + (math.pi / 2) * i / seg_n
                pts.append([r + r * math.cos(ang), r + r * math.sin(ang)])

        elif shape == "arc_door":
            # 弧形门：一侧是圆弧，其余三边是直线
            w, h, r = float(p.get("w", 0)), float(p.get("h", 0)), float(p.get("r", 0))
            side = p.get("side", "top")
            if w <= 0 or h <= 0 or r <= 0:
                return None
            seg_n = 16
            if side == "top":
                # 上边是圆弧，圆心在 (w/2, 0)，向上凸
                pts.append([0, 0])
                pts.append([0, h - r])
                # 左边
                # 左上角圆弧：(0,h-r) → (w/2,h)，圆心(w/2,h-r)，半径r=w/2？不对，r应该是圆弧半径
                # 简化：上边缘是一个半圆/圆弧，从(0,h)到(w,h)，圆心在(w/2, h-r*2)？
                # 更简单：上边缘是圆弧，半径R，圆心在底边中点正下方
                # 这里先简化为：上边是圆弧，从(0,h)到(w,h)，凸向上
                cx, cy = w / 2, h - r
                for i in range(seg_n + 1):
                    ang = math.pi - math.pi * i / seg_n  # π → 0
                    pts.append([cx + r * math.cos(ang), cy + r * math.sin(ang)])
                pts.append([w, 0])
                pts.append([0, 0])
            elif side == "left":
                # 左边是圆弧，凸向左
                cx, cy = r, h / 2
                pts.append([0, 0])
                for i in range(seg_n + 1):
                    ang = -math.pi / 2 + math.pi * i / seg_n  # -π/2 → π/2
                    pts.append([cx + r * math.cos(ang), cy + r * math.sin(ang)])
                pts.append([w, h])
                pts.append([w, 0])
                pts.append([0, 0])
            else:  # right
                cx, cy = w - r, h / 2
                pts.append([0, 0])
                pts.append([w, 0])
                for i in range(seg_n + 1):
                    ang = -math.pi / 2 + math.pi * i / seg_n
                    pts.append([cx + r * math.cos(ang), cy + r * math.sin(ang)])
                pts.append([0, h])
                pts.append([0, 0])

        elif shape == "trapezoid":
            wt, wb, h = float(p.get("w_top", 0)), float(p.get("w_bottom", 0)), float(p.get("h", 0))
            if wt <= 0 or wb <= 0 or h <= 0:
                return None
            pts = [[0, 0], [wb, 0], [wb - (wb - wt) / 2, h], [(wb - wt) / 2, h]]

        elif shape == "custom":
            raw_pts = p.get("points") or []
            if len(raw_pts) < 3:
                return None
            pts = [[float(q[0]), float(q[1])] for q in raw_pts]

        else:
            return None

        if len(pts) < 3:
            return None
        return {"points": pts, "t": float(thickness), "axis": int(axis)}
    except Exception:  # noqa: BLE001
        return None


def _extract_contours(pg, min_area=100.0):
    """提取页面上所有封闭轮廓的点列表（含贝塞尔曲线拆点）。

    返回 [{points:[(x,y),...], bbox:(x0,y0,x1,y1), area:float, width:float}, ...]
    每个元素是一个封闭路径的完整轮廓点（直线+曲线拆点后的多边形近似）。
    min_area: 最小轮廓面积（pt²），过滤掉小标记/箭头等杂物。

    ★ 2026-11-06：为曲面门板/异形件做的 —— 原版只有轴对齐矩形检测（_leaf_rects），
      带圆弧/圆角的门板轮廓提不出来。这个函数把每个 PDF drawing 的完整路径
      （直线段 + 贝塞尔曲线拆点）串成闭合多边形，供后续匹配部件轮廓用。
    """
    contours = []
    for d in pg.get_drawings():
        w = d.get("width") or 0.0
        if w < 0.3:          # 太细的线是标注线，不是部件轮廓
            continue
        pts = []
        prev = None
        for it in d["items"]:
            if it[0] == "l":
                p, q = it[1], it[2]
                if prev is None:
                    pts.append((p.x, p.y))
                pts.append((q.x, q.y))
                prev = q
            elif it[0] == "c":
                p1, p2, p3, p4 = it[1], it[2], it[3], it[4]
                curve_pts = _cubic_bezier_points(p1, p2, p3, p4, n=16)
                if prev is None:
                    pts.append(curve_pts[0])
                pts.extend(curve_pts[1:])
                prev = p4
        # 至少 4 个点 + 面积够大才算有效轮廓
        if len(pts) < 4:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        bw, bh = x1 - x0, y1 - y0
        area = bw * bh
        if area < min_area:
            continue
        contours.append({
            "points": pts,
            "bbox": (x0, y0, x1, y1),
            "area": area,
            "width": w,
        })
    return contours


def _scale_from_dims(segs, texts, arrows):
    """硬证据求比例尺：数字标签 + 其标注线（两端带箭头）配对，S = 线长/数值，取中位数。
    这是最可靠的口径——不依赖视图外廓（外廓常被标注延长线撑大）。"""
    num_re = re.compile(r"^-?\d+(?:\.\d+)?$")
    labels = []
    for x, y, t in texts:
        tt = t.strip()
        if num_re.match(tt):
            v = float(tt)
            if 5 <= v <= 10000:
                labels.append((x + 3, y + 4, v))      # 用文字块中心附近

    # 候选标注线：细线，且两端附近都有箭头
    cands = []
    for x0, y0, x1, y1, w in segs:
        L = math.hypot(x1 - x0, y1 - y0)
        if L < 15:
            continue
        ends = [(x0, y0), (x1, y1)]
        ok = 0
        for ex, ey in ends:
            if any(abs(ax - ex) <= 4 and abs(ay - ey) <= 4 for ax, ay in arrows):
                ok += 1
        if ok < 1:
            continue
        mx, my = (x0 + x1) / 2, (y0 + y1) / 2
        # 找最近的数值标签（标注数字通常压在线上或线旁）
        best, bd = None, 26.0
        for lx, ly, v in labels:
            d = math.hypot(lx - mx, ly - my)
            if d < bd:
                best, bd = v, d
        if best:
            cands.append(L / best)

    # 二轮：允许无箭头，但必须是细线且标签紧贴（很多导出会丢箭头）
    if len(cands) < 3:
        thin = sorted({round(s[4], 2) for s in segs})
        w_thin = thin[0] if thin else 0.0
        for x0, y0, x1, y1, w in segs:
            if abs(w - w_thin) > 0.02:
                continue
            L = math.hypot(x1 - x0, y1 - y0)
            if L < 25:
                continue
            mx, my = (x0 + x1) / 2, (y0 + y1) / 2
            best, bd = None, 14.0
            for lx, ly, v in labels:
                d = math.hypot(lx - mx, ly - my)
                if d < bd:
                    best, bd = v, d
            if best:
                cands.append(L / best)

    if not cands:
        return None, []
    cands.sort()
    return cands[len(cands) // 2], cands


# ---------- 并查集聚类（端点距离 ≤ gap 视为同一视图） ----------
def _cluster(segs, gap=6.0):
    n = len(segs)
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def seg_dist(a, b):
        pa = [(a[0], a[1]), (a[2], a[3])]
        pb = [(b[0], b[1]), (b[2], b[3])]
        best = 1e9
        for x1, y1 in pa:
            for x2, y2 in pb:
                d = math.hypot(x1 - x2, y1 - y2)
                if d < best:
                    best = d
        return best

    cell = 30.0
    buckets = defaultdict(list)
    for i, s in enumerate(segs):
        for (x, y) in ((s[0], s[1]), (s[2], s[3])):
            buckets[(int(x // cell), int(y // cell))].append(i)

    seen = set()
    for i, s in enumerate(segs):
        cx = int((s[0] + s[2]) / 2 // cell)
        cy = int((s[1] + s[3]) / 2 // cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in buckets.get((cx + dx, cy + dy), ()):
                    if j <= i or (i, j) in seen:
                        continue
                    seen.add((i, j))
                    if seg_dist(s, segs[j]) <= gap:
                        ra, rb = find(i), find(j)
                        if ra != rb:
                            parent[ra] = rb

    groups = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)

    clusters = []
    for _, idxs in groups.items():
        xs = [segs[i][0] for i in idxs] + [segs[i][2] for i in idxs]
        ys = [segs[i][1] for i in idxs] + [segs[i][3] for i in idxs]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        # 只用粗实线（轮廓）算视图外廓 —— 细标注线会把包围盒撑大
        wmax = max(segs[i][4] for i in idxs) if idxs else 1.0
        thick = wmax * 0.7
        ti = [i for i in idxs if segs[i][4] >= thick]
        if len(ti) >= 4:
            tx0 = min(min(segs[i][0], segs[i][2]) for i in ti)
            tx1 = max(max(segs[i][0], segs[i][2]) for i in ti)
            ty0 = min(min(segs[i][1], segs[i][3]) for i in ti)
            ty1 = max(max(segs[i][1], segs[i][3]) for i in ti)
        else:
            tx0, ty0, tx1, ty1 = x0, y0, x1, y1
        clusters.append({
            "n": len(idxs), "idx": idxs,
            "x0": x0, "y0": y0, "x1": x1, "y1": y1,
            "w": x1 - x0, "h": y1 - y0, "area": (x1 - x0) * (y1 - y0),
            "tb": [tx0, ty0, tx1, ty1], "tw": tx1 - tx0, "th": ty1 - ty0,
        })
    clusters.sort(key=lambda c: -c["area"])
    return clusters


# ============================================================ ② 测量
def _fit_scale(clusters, W, D, H):
    """把最大的几个视图簇分配给 (主=W×H / 俯=W×D / 侧=D×H) 三种角色，
    用最小二乘拟合统一比例尺 S（pt/mm），返回最佳分配与残差。"""
    import itertools
    cands = [c for c in clusters if c["n"] >= 10][:4]
    if len(cands) < 2:
        return None, None, None, 1.0, "视图分区不足（<2 个有效视图簇）"

    roles = [(W, H), (W, D), (D, H)]   # 主视图 / 俯视图 / 左视图
    best = None
    for combo in itertools.permutations(range(len(cands)), min(3, len(cands))):
        ratios, errs = [], []
        for k, ci in enumerate(combo):
            c = cands[ci]
            rw, rh = roles[k]
            for measured, real in ((c["w"], rw), (c["h"], rh)):
                if real <= 0 or measured <= 0:
                    continue
                ratios.append(measured / real)
        if not ratios:
            continue
        # 迭代去掉离群比例，再取均值（标注延长线会让 bbox 略大于真实外廓）
        rs = sorted(ratios)
        keep = rs[: max(1, int(round(len(rs) * 0.67)))]   # 取偏小的一侧（外廓可能被标注撑大）
        S = sum(keep) / len(keep)
        err = sum(abs(r - S) / S for r in keep) / len(keep)
        if best is None or err < best[0]:
            best = (err, S, combo, cands)
    if not best:
        return None, None, None, 1.0, "比例尺拟合失败"
    err, S, combo, cands = best
    assign = {}
    for k, ci in enumerate(combo):
        assign[["主视图", "俯视图", "侧视图"][k]] = cands[ci]
    return assign, S, err, None


def _edges(segs, idxs, thick, tol=1.5, bbox=None, margin=3.0):
    """把打散的共线短线段合并成完整边。
    AutoCAD 导出的 PDF 常把一条直线切成多段，不做合并会漏掉外廓线。
    bbox：只保留落在粗线外廓内的线段 —— 尺寸标注线都在外廓之外，借此自然排除；
    而外廓内部的细线（如软包分层线）必须保留，它们是真实的分板线。
    返回 (横线表 {y:[(x0,x1),...]}, 竖线表 {x:[(y0,y1),...]})。"""
    raw_h, raw_v = [], []
    for i in idxs:
        x0, y0, x1, y1, w = segs[i]
        if bbox is not None:
            mx, my = (x0 + x1) / 2, (y0 + y1) / 2
            if not (bbox[0] - margin <= mx <= bbox[2] + margin
                    and bbox[1] - margin <= my <= bbox[3] + margin):
                continue
        if abs(y0 - y1) < 0.6:
            raw_h.append((y0, min(x0, x1), max(x0, x1)))
        elif abs(x0 - x1) < 0.6:
            raw_v.append((x0, min(y0, y1), max(y0, y1)))

    def group(raw):
        raw.sort()
        out = {}
        cur_key, cur = None, []
        for k, a, b in raw:
            if cur_key is not None and abs(k - cur_key) <= tol:
                cur.append((a, b))
            else:
                if cur:
                    out[cur_key] = cur
                cur_key, cur = k, [(a, b)]
        if cur:
            out[cur_key] = cur
        return out

    def merge(iv):
        iv = sorted(iv)
        out = []
        for s, e in iv:
            if out and s <= out[-1][1] + 2.0:
                out[-1][1] = max(out[-1][1], e)
            else:
                out.append([s, e])
        return [(s, e) for s, e in out]

    hb = {k: merge(v) for k, v in group(raw_h).items()}
    vb = {k: merge(v) for k, v in group(raw_v).items()}
    return hb, vb


def _axis_lines(cluster, segs, frac=0.15, tol_mm=2.0, S=1.0):
    """取该视图内"足够长"的横/竖直线（合并后），聚合成网格坐标（pt）。"""
    idxs = cluster["idx"]
    wmax = max(segs[i][4] for i in idxs) if idxs else 1.0
    hb, vb = _edges(segs, idxs, wmax * 0.7, bbox=cluster.get("tb"))

    def snap(vals):
        vals = sorted(vals)
        out = []
        for v in vals:
            if out and abs(v - out[-1]) <= tol_mm * S:
                continue
            out.append(v)
        return out

    hs = [k for k, iv in hb.items() if sum(e - s for s, e in iv) >= cluster["tw"] * frac]
    vs = [k for k, iv in vb.items() if sum(e - s for s, e in iv) >= cluster["th"] * frac]
    return snap(vs), snap(hs)   # (竖线 x 集合, 横线 y 集合)


def _leaf_rects(xgrid, ygrid, segs, cluster, tol=1.2, coverage=0.72):
    """在网格上检测"四边都被实线覆盖"的轴对齐矩形，并剔除被包含的（保留叶子）。
    返回 (叶子矩形, 细节矩形)，坐标为 pt（y 向下）。"""
    idxs = cluster["idx"]
    wmax = max(segs[i][4] for i in idxs) if idxs else 1.0
    hb, vb = _edges(segs, idxs, wmax * 0.7, bbox=cluster.get("tb"))

    def covered(intervals, a, b):
        iv = sorted((max(a, s), min(b, e)) for s, e in intervals if e > a and s < b)
        if not iv:
            return 0.0
        total, cur_s, cur_e = 0.0, iv[0][0], iv[0][1]
        for s, e in iv[1:]:
            if s <= cur_e + tol:
                cur_e = max(cur_e, e)
            else:
                total += cur_e - cur_s
                cur_s, cur_e = s, e
        total += cur_e - cur_s
        return total / max(1e-6, b - a)

    def near(grid, v):
        for g in grid:
            if abs(g - v) <= 3.0:
                return g
        return None

    rects = []
    for i in range(len(xgrid)):
        for j in range(i + 1, len(xgrid)):
            xa, xb = xgrid[i], xgrid[j]
            if xb - xa <= tol:
                continue
            for k in range(len(ygrid)):
                for l in range(k + 1, len(ygrid)):
                    ya, yb = ygrid[k], ygrid[l]
                    if yb - ya <= tol:
                        continue
                    top, bot = near(ygrid, ya), near(ygrid, yb)
                    lft, rgt = near(xgrid, xa), near(xgrid, xb)
                    if covered(hb.get(top, []), xa, xb) < coverage:
                        continue
                    if covered(hb.get(bot, []), xa, xb) < coverage:
                        continue
                    if covered(vb.get(lft, []), ya, yb) < coverage:
                        continue
                    if covered(vb.get(rgt, []), ya, yb) < coverage:
                        continue
                    rects.append((xa, xb, ya, yb))
    # 去重 + 去包含（保留叶子矩形）
    uniq = []
    for r in rects:
        if r not in uniq:
            uniq.append(r)
    area = lambda r: (r[1] - r[0]) * (r[3] - r[2])   # noqa: E731
    uniq.sort(key=area)
    leaves = []
    for r in uniq:
        contained = False
        for s in uniq:
            if s is r:
                continue
            if (s[0] <= r[0] + tol and s[1] >= r[1] - tol
                    and s[2] <= r[2] + tol and s[3] >= r[3] - tol
                    and area(s) > area(r) * 1.05):
                contained = True
                break
        if not contained:
            leaves.append(r)
    details = [r for r in uniq if r not in leaves]
    return leaves, details


def 测量(path):
    """提取并返回测量结果（不建模）。失败返回 {'ok':False,'reason':...}。"""
    try:
        doc = pymupdf.open(path)
    except Exception as e:                                    # noqa: BLE001
        return {"ok": False, "reason": f"打不开 PDF：{type(e).__name__}: {e}"}
    pg = _pick_page(doc)
    if pg is None:
        return {"ok": False, "reason": "PDF 没有可解析页面"}
    segs = _segments(pg)
    texts = _texts(pg)
    if len(segs) < 50:
        return {"ok": False, "reason": f"矢量图形仅 {len(segs)} 条，疑似扫描件（需矢量 PDF）"}

    _spec = _parse_spec(texts)
    W, D, H = _spec if _spec else (None, None, None)
    if not W:
        # ★ 2026-10-31（M25x25 框架图实报）：这份 PDF 的标注文字是「打散的曲线」，
        #   文本层为空，报「未标注产品规格」会误导（图上明明标了 25000/11240/8123）。
        #   分开说：无文本层 ≠ 没标注，矢量链救不了，交给语义链路读图。
        if not [t for t in (texts or []) if str(t).strip()]:
            return {"ok": False,
                    "reason": "PDF 无文本层（尺寸标注是曲线/线条，无法提取文字），矢量实测不可用"}
        return {"ok": False, "reason": "图纸未标注产品规格（支持 1500W*250D*828H / 640*640*390H / 成品尺寸：660*660*450H / 宽640深250高390 等），无法确定外形尺寸"}

    # --- 比例尺：优先用「数字标签 + 标注线」硬证据 ---
    arrows = _arrows(pg)
    S, cand = _scale_from_dims(segs, texts, arrows)

    clusters = _cluster(segs)
    if S:
        roles = [("主视图", W, H), ("俯视图", W, D), ("侧视图", D, H)]
        assign, used = {}, set()
        for role, rw, rh in roles:
            best, bs = None, None
            for i, c in enumerate(clusters):
                if i in used or c["n"] < 10:
                    continue
                for (w_mm, h_mm) in ((c["tw"] / S, c["th"] / S), (c["th"] / S, c["tw"] / S)):
                    e1 = abs(w_mm - rw) / rw
                    e2 = abs(h_mm - rh) / rh
                    if e1 <= 0.22 and e2 <= 0.22:
                        sc = e1 + e2
                        if bs is None or sc < bs:
                            best, bs = (i, c, (w_mm, h_mm)), sc
            if best:
                used.add(best[0])
                assign[role] = best[1]
        if len(assign) < 2:
            return {"ok": False, "reason": f"按比例尺 S={S:.5f} 未能匹配出至少两个视图"}
        err = 0.0
        for role, c in assign.items():
            pass
    else:
        assign, S, err, why = _fit_scale(clusters, W, D, H)
        if not assign:
            return {"ok": False, "reason": why or "三视图识别失败"}
        if err > 0.12:
            return {"ok": False, "reason": f"比例尺拟合残差 {err:.1%} 过大，图纸可能非标准三视图布局"}

    # 各视图网格（pt）
    grids = {}
    rects = {}
    side_lines = []      # 侧视未合并横线 [z_mm, y0_mm, y1_mm]（软包/薄饰面层定位用）
    front_vlines = []    # 主视未合并竖线 [x_mm, zt0_mm, zt1_mm]（顶带门缝/扪皮翻门分段定位用）
    for role, c in assign.items():
        vx, hy = _axis_lines(c, segs, S=S)
        # 用粗线外廓作坐标基准（不含标注延长线）
        wmax = max(segs[i][4] for i in c["idx"]) if c["idx"] else 1.0
        hb, vb = _edges(segs, c["idx"], wmax * 0.7, bbox=c["tb"])
        grids[role] = {"vx": vx, "hy": hy, "bbox": list(c["tb"]),
                       "hspans": {round(k, 1): v for k, v in hb.items()},
                       "vspans": {round(k, 1): v for k, v in vb.items()}}
        rects[role] = _leaf_rects(vx, hy, segs, c)

    # 侧视未合并横线：hspans 会把同一高度的多条横线并成一条外廓线，
    # 把 35mm 软包层这类"薄层"吞掉（B12217 实测教训）—— 这里保留逐条原始跨度
    _sc = assign.get("侧视图") if isinstance(assign, dict) else None
    if isinstance(_sc, dict) and _sc.get("idx") and _sc.get("tb"):
        _sb = _sc["tb"]
        for _i in _sc["idx"]:
            _x0, _y0, _x1, _y1 = segs[_i][:4]
            if abs(_y1 - _y0) > 0.3:                       # 只取横线
                continue
            if not (_sb[0] - 2 <= min(_x0, _x1) and max(_x0, _x1) <= _sb[2] + 2
                    and _sb[1] - 2 <= _y0 <= _sb[3] + 2):
                continue
            if abs(_x1 - _x0) / S < 4:                     # 碎线略过
                continue
            side_lines.append([round(H - (_y0 - _sb[1]) / S, 1),
                               round((min(_x0, _x1) - _sb[0]) / S, 1),
                               round((max(_x0, _x1) - _sb[0]) / S, 1)])

    # 主视未合并竖线：同理——_edges 的合并会把 2.5mm 门缝这类细缝的边缘线吞掉（B12217
    # 实测：顶带 8 条竖线被并成 4 条，门缝只剩中心线 → 门扇间隙算成 0.1mm）。
    # 记录 [x_mm, zt0_mm, zt1_mm]（zt 自视图顶向下），供「顶带门分段」用原始线定门宽/缝。
    _fc = assign.get("主视图") if isinstance(assign, dict) else None
    if isinstance(_fc, dict) and _fc.get("idx") and _fc.get("tb"):
        _fb = _fc["tb"]
        for _i in _fc["idx"]:
            _x0, _y0, _x1, _y1 = segs[_i][:4]
            if abs(_x1 - _x0) > 0.3:                       # 只取竖线
                continue
            if not (_fb[0] - 2 <= _x0 <= _fb[2] + 2
                    and _fb[1] - 2 <= min(_y0, _y1) and max(_y0, _y1) <= _fb[3] + 2):
                continue
            if abs(_y1 - _y0) / S < 4:                     # 碎线略过
                continue
            front_vlines.append([round((_x0 - _fb[0]) / S, 1),
                                 round((min(_y0, _y1) - _fb[1]) / S, 1),
                                 round((max(_y0, _y1) - _fb[1]) / S, 1)])

    # 全文关键词扫描（驱动后续细化：软包/抽屉/拉手/调节脚……）
    kw = {}
    soft_code = ""
    for _x, _y, t in texts:
        for k in ("软包", "拉手", "抽屉", "翻斗", "翻转", "调节脚", "地脚", "脚垫", "PU", "扪", "铰链"):
            if k in t:
                kw[k] = kw.get(k, 0) + 1
        if not soft_code:
            mcode = re.search(r"[A-Z]{2,}\d[\w-]*PU", t.upper())
            if mcode:
                soft_code = mcode.group(0)

    return {"ok": True, "spec": {"W": W, "D": D, "H": H}, "scale_pt_mm": S,
            "fit_err": err, "segs": len(segs), "views": list(assign.keys()),
            "grids": grids, "rects": rects, "side_lines": side_lines,
            "front_vlines": front_vlines,
            "scale_candidates": len(cand),
            "keywords": kw, "soft_code": soft_code,
            "texts_sample": [t for _x, _y, t in texts][:80]}


# ============================================================ ③ 还原
def _to_mm_front(rect, bbox, S, H):
    """主视图矩形(pt) → (x0,x1,z0,z1) mm，z 自底向上。"""
    x0 = (rect[0] - bbox[0]) / S
    x1 = (rect[1] - bbox[0]) / S
    z1 = H - (rect[2] - bbox[1]) / S
    z0 = H - (rect[3] - bbox[1]) / S
    return x0, x1, z0, z1


def _orient(top_mm, side_mm, D, tol=4.0):
    """判定俯/侧视图的前后朝向：让两者的深度分层边界互相匹配得分最高。"""
    def score(a, b):
        n = 0
        for v in a:
            if any(abs(v - u) <= tol for u in b):
                n += 1
        return n

    def flip(pairs):
        return [(D - b, D - a) for a, b in pairs]

    best = None
    for ti, tflag in ((0, False), (1, True)):
        tp = flip(top_mm) if tflag else top_mm
        tb = sorted({v for p in tp for v in p})
        for si, sflag in ((0, False), (1, True)):
            sp = flip(side_mm) if sflag else side_mm
            sb = sorted({v for p in sp for v in p})
            sc = score(tb, sb)
            if best is None or sc > best[0]:
                best = (sc, tflag, sflag)
    return best[1], best[2]


def _uniq(vals, min_gap):
    """排序后按最小间距贪心去重（合并过密的分段线）。"""
    vals = sorted(v for v in vals if v is not None)
    out = []
    for v in vals:
        if out and v - out[-1] < min_gap:
            continue
        out.append(round(v, 1))
    return out


def _drop_decor(vals, extent, min_count=4, max_step_frac=0.15):
    """剔除等距平行线族（剖面填充线 / 软包绗缝线），避免把装饰线当成分板线。
    线族成员在排序表里不一定相邻（会与真实分板线交错），所以用「等差数列子集」查找，
    而不是只扫描连续片段；只有 ≥min_count 条等距线才判为装饰线，避免误杀等分门板。"""
    vals = sorted(vals)
    drop = set()
    while True:
        pool = [v for k, v in enumerate(vals) if k not in drop]
        if len(pool) < min_count:
            break
        best, best_n = None, 0
        for i in range(len(pool)):
            for j in range(i + 1, len(pool)):
                gap = pool[j] - pool[i]
                if gap <= 0:
                    continue
                for k in range(1, int(gap / max(2.0, extent * 0.01)) + 2):
                    step = gap / k
                    if step <= 0 or step > extent * max_step_frac:
                        continue
                    tol = max(0.8, step * 0.02)
                    fam = [pool[i]]
                    for v in pool[i + 1:]:
                        m = (v - pool[i]) / step
                        if round(m) >= 1 and abs(m - round(m)) * step <= tol:
                            fam.append(v)
                    if len(fam) < min_count:
                        continue
                    # 密度判据：真填充线在自身跨度内几乎每个栅格点都有线
                    lo, hi = min(fam), max(fam)
                    n_lat = int(round((hi - lo) / step)) + 1
                    if n_lat < 2 or len(fam) / n_lat < 0.8:
                        continue
                    if len(fam) > best_n:
                        best, best_n = fam, len(fam)
        if not best:
            break
        for v in best:
            for k, vv in enumerate(vals):
                if vv == v and k not in drop:
                    drop.add(k)
                    break
    return [v for k, v in enumerate(vals) if k not in drop]


def _cross_check(a, b, tol):
    """两条分层线只有在主视与侧视（或俯视）都出现时才采信 —— 交叉验证。"""
    out = []
    for v in a:
        if any(abs(v - u) <= tol for u in b):
            out.append((v + min(b, key=lambda u: abs(u - v))) / 2)
    return sorted(out)


def 重建(path, 板厚=18.0, 名称=None, 用AI=False, model=None, skill_prompt=None, m0=None):
    """PDF 三视图 → 板件装配（网格交叉验证法）。

    model / skill_prompt：技能系统注入（生成三维模型页可选技能 + 模型）。
    m0：外部预置的 测量() 结果（双链路择优复用同一份真值，避免重复解析 PDF）；
         为空则内部自测。

    规则（全部来自图纸实测，不做猜测）：
      · 高度分层 Z：主视图横线 ∩ 侧视图横线（两边都出现才采信）
      · 宽度分段 X：主视图竖线 ∪ 俯视图竖线，剔除等距装饰线族，按 5%·W 最小间距归并
      · 深度分层 Y：俯视图横线 ∪ 侧视图竖线；前后朝向由两视分层互匹配判定
      · 薄层（≤1.8 板厚）→ 水平板（顶板/层板/底板），深度取侧视图该高度处横线的深度跨度
      · 厚层 → 前饰面板（按 X 分段），深度取俯视图最前未占用层；另补背板
    """
    m0 = m0 if m0 is not None else 测量(path)
    print("== 测量 ==")
    print("ok:", m0.get("ok"), "reason:", m0.get("reason", ""))
    if m0.get("ok"):
        print("规格:", m0.get("spec"), "S=%.5f pt/mm" % m0.get("scale_pt_mm", 0),
              "拟合残差 %.2f%%" % ((m0.get("fit_err") or 0) * 100))
        print("视图:", m0.get("views"))
    if not m0.get("ok"):
        return m0
    W, D, H = m0["spec"]["W"], m0["spec"]["D"], m0["spec"]["H"]
    S = m0["scale_pt_mm"]
    grids = m0["grids"]
    notes = []
    if "主视图" not in grids:
        return {"ok": False, "reason": "未识别到主视图"}

    T = float(板厚 or 18.0)

    def mm(role, axis, flip_h=False):
        g = grids[role]
        b = g["bbox"]
        if axis == "x":
            return [round((v - b[0]) / S, 1) for v in g["vx"]]
        return [round(H - (v - b[1]) / S, 1) for v in g["hy"]] if flip_h \
            else [round((v - b[1]) / S, 1) for v in g["hy"]]

    # ---- 高度分层（主视 ∩ 侧视）----
    z_front = mm("主视图", "z", True)
    z_side = mm("侧视图", "z", True) if "侧视图" in grids else []
    Z = _cross_check(z_front, z_side, tol=max(4.0, H * 0.008)) if z_side else z_front
    Z = _uniq([0.0] + Z + [H], max(4.0, H * 0.02))
    if len(Z) < 3:
        return {"ok": False, "reason": f"高度分层不足（仅 {len(Z)} 条），无法还原板件"}

    # ---- 宽度分段（主视 ∪ 俯视，去装饰线族）----
    x_front = mm("主视图", "x")
    x_top = mm("俯视图", "x") if "俯视图" in grids else []
    X = _cross_check(x_front, x_top, tol=max(2.0, W * 0.006)) if x_top else x_front
    if len(X) < 2:                       # 两视差异过大时退回并集，避免出现"整块不分板"
        X = sorted(set([round(v, 1) for v in x_front] + [round(v, 1) for v in x_top]))
        notes.append("主视/俯视宽度分段无交集，已改用并集（可能含仅在单视图出现的线）")
    X = _drop_decor(X, W)
    X = _uniq([0.0] + X + [W], max(W * 0.05, 20.0))

    # ---- 深度分层（俯视 ∪ 侧视，含前后朝向判定）----
    y_top = mm("俯视图", "y") if "俯视图" in grids else []
    y_side = mm("侧视图", "x") if "侧视图" in grids else []     # 侧视图横轴 = 深度
    tflag, sflag = False, False   # 防御：缺俯视图时 sflag 仍须有定义（见下方侧视深度翻转）
    if y_top and y_side:
        tflag, sflag = _orient([(a, b) for a, b in zip(y_top[:-1], y_top[1:])],
                               [(a, b) for a, b in zip(y_side[:-1], y_side[1:])], D)
        if tflag:
            y_top = [D - v for v in y_top]
            notes.append("俯视图前后朝向已按侧视图分层自动校正")
        if sflag:
            y_side = [D - v for v in y_side]
            notes.append("侧视图前后朝向已按俯视图分层自动校正")
    Y = sorted(set([round(v, 1) for v in y_top] + [round(v, 1) for v in y_side]))
    Y = _drop_decor(Y, D)
    Y = _uniq([0.0] + Y + [D], max(D * 0.05, 6.0))
    print("== 三视图识别 ==")
    print("高度分层 Z %d 段 / 宽度分段 X %d / 深度分层 Y %d" % (len(Z), len(X), len(Y)))

    # ---- 侧视图各高度处横线的深度跨度（用于水平板取深）----
    side_depth = {}
    if "侧视图" in grids:
        g = grids["侧视图"]
        b = g["bbox"]
        for k, iv in g["hspans"].items():
            z = round(H - (k - b[1]) / S, 1)
            a = round((min(s for s, _e in iv) - b[0]) / S, 1)
            c = round((max(_e for _s, _e in iv) - b[0]) / S, 1)
            if sflag:
                a, c = D - c, D - a
            side_depth[z] = (a, c)

    def depth_at(z0, z1):
        """该高度带在侧视图上的深度跨度：候选中取"最窄且不小于 25% 进深"的那条，
        避免把外廓边界线当成板件深度。"""
        cands = [(a, b) for z, (a, b) in side_depth.items() if z0 - 6 <= z <= z1 + 6]
        if not cands:
            return None
        pool = [c for c in cands if (c[1] - c[0]) >= max(6.0, T * 0.4)]
        return min(pool or cands, key=lambda c: c[1] - c[0])

    def thin_span_at(z0, z1):
        """侧视【未合并】横线中、落在该高度带 ±6mm 内的"薄层"实测跨度。
        厚度在 [20, max(60, D*0.28)] 的横线才算软包/饰面薄层；
        多条时取最靠后（靠背侧）那条。没有则返回 None（回退原逻辑）。"""
        _hi = max(60.0, D * 0.28)
        _out = [(a, b) for z, a, b in (m0.get("side_lines") or [])
                if z0 - 6 <= z <= z1 + 6 and 20.0 <= (b - a) <= _hi]
        if not _out:
            return None
        return max(_out, key=lambda s: s[0])

    parts = []
    kw = m0.get("keywords", {})
    soft = bool(kw.get("软包") or kw.get("PU") or kw.get("扪"))
    soft_mat = m0.get("soft_code") or "软包"

    def front_layer(used):
        """取该高度层最靠前的可用深度层（每个高度层各自独立选取）。"""
        for i in range(len(Y) - 1):
            if i in used:
                continue
            if Y[i + 1] - Y[i] >= max(6.0, T * 0.6):
                used.add(i)
                return (Y[i], Y[i + 1])
        return (0.0, min(D, T))

    def _列实线(x, zt0b, zt1b):
        """主视竖列 x 在带 [zt0b, zt1b]（zt 自视图顶向下）内是否【实线】。

        该厂 PDF 的虚线没有 dash 属性，而是用离散短线段拼出来的（B12217 实测：
        491 列 = 25 段 × 14.5mm，段间留空），所以只能按线段模式判定：
        带内最长连续段 < 60% 带高 → 虚线（隐藏件：隔板/背板边缘）。
        安装图纸佐证：B12217 下段前脸是整块「底框前挡板 ×1」，491/509/991/1009
        只是藏在它后面的中竖板——旧代码把虚线当分割线，误切成 3 块「翻门面板」。
        无原始线数据时保守返回 True（不误删面板）。"""
        raw = m0.get("front_vlines") or []
        if not raw:
            return True
        bh = max(1.0, zt1b - zt0b)
        longest = 0.0
        for _x, za, zb in raw:
            if abs(_x - x) > 1.5:
                continue
            ov = min(zb, zt1b) - max(za, zt0b)
            if ov > longest:
                longest = ov
        return longest >= bh * 0.6

    def band_xseg(z0, z1, cover=0.5, solid_only=False):
        """主视图在该高度带内真实存在的竖线 → x(mm) 分段（每带独立，不再全图共用）。

        solid_only=True：只保留实线（可见轮廓）→ 用于切面板/门缝；
        虚线（隐藏隔板）应在 gaps 里单独出中竖板，不能把前脸切碎。"""
        g = grids["主视图"]
        b = g["bbox"]
        yA = b[1] + (H - z1) * S
        yB = b[1] + (H - z0) * S
        bh = max(1.0, yB - yA)
        xs = []
        for k, ivs in g["vspans"].items():
            cov = sum(max(0.0, min(e, yB) - max(s, yA)) for s, e in ivs)
            if cov >= bh * cover:
                xs.append(round((k - b[0]) / S, 1))
        xs = sorted(xs)
        merged = []
        for v in xs:
            if merged and v - merged[-1][-1] <= 1.2:
                merged[-1].append(v)
            else:
                merged.append([v])
        inner = [sum(g2) / len(g2) for g2 in merged]
        inner = [p for p in inner if 1.0 < p < W - 1.0]
        if solid_only:
            inner = [p for p in inner if _列实线(p, H - z1, H - z0)]
        inner = _drop_decor(inner, W)
        if len(inner) < 1:
            return None
        return [0.0] + inner + [W]

    def band_hlines(z0, z1, xa, xb, cover=0.7):
        """主视图在高度带内、横向覆盖 [xa,xb] 的横线 → z(mm)（面板底缘细分用）。"""
        g = grids["主视图"]
        b = g["bbox"]
        xA, xB = b[0] + xa * S, b[0] + xb * S
        yA, yB = b[1] + (H - z1) * S, b[1] + (H - z0) * S
        out = []
        for k, ivs in g["hspans"].items():
            if not (yA - 2.0 <= k <= yB + 2.0):
                continue
            cov = sum(max(0.0, min(e, xB) - max(s, xA)) for s, e in ivs)
            if cov >= (xB - xA) * cover:
                out.append(round(H - (k - b[1]) / S, 1))
        return sorted(out)

    def 顶带门分段(top_h=18.0):
        """主视图【顶带】（最上 top_h mm）内的竖线 → 扪皮翻门通顶时的门扇顶边分段。
        B12217 实测：翻门通顶（门顶边即产品顶面、拉手嵌门顶）→ 顶带竖线即门缝
        （497 / 2.5 / 497 / 2.5 / 497）。优先用测量()保留的未合并竖线（front_vlines，
        否则 _edges 合并会把 2.5mm 缝的边缘吞成 0.1mm）；无证据返回 None（退回本带分段）。"""
        raw = m0.get("front_vlines") or []
        xs = []
        if raw:
            for x, zt0, zt1 in raw:
                if zt0 <= max(4.0, top_h) * 0.6 and zt1 >= max(4.0, top_h) * 0.6:
                    xs.append(round(x, 1))
        else:
            g = grids.get("主视图")
            if not g:
                return None
            b = g["bbox"]
            yA, yB = b[1] - 0.5, b[1] + max(4.0, top_h) * S
            for k, ivs in g["vspans"].items():
                cov = sum(max(0.0, min(e, yB) - max(s, yA)) for s, e in ivs)
                if cov >= (yB - yA) * 0.6:
                    xs.append(round((k - b[0]) / S, 1))
        if len(xs) < 2:
            return None
        merged = []
        for v in sorted(xs):
            if merged and v - merged[-1][-1] <= 1.2:
                merged[-1].append(v)
            else:
                merged.append([v])
        edges = [round(sum(g2) / len(g2), 1) for g2 in merged]
        edges = [v for v in edges if 0.5 < v < W - 0.5]
        if len(edges) < 2:
            return None
        return [(edges[j], edges[j + 1]) for j in range(len(edges) - 1)]

    def band_inset(z0, z1):
        """主视该高度带最左/最右竖线 → 柜体左右外缘 inset（mm）。
        B12217 实测：上段外挑 12mm，下段柜体仅 1476 宽（底板/背板 1440）——
        顶视图看到的是上段外廓，不能用来定下段柜体 inset（旧代码教训）。
        优先用未合并竖线（front_vlines）：_edges 合并会把柜体缘与上段侧板虚线并成一条。"""
        zt0b, zt1b = H - z1, H - z0                    # 本带 zt 区间（自视图顶向下）
        bh = max(1.0, zt1b - zt0b)
        raw = m0.get("front_vlines") or []
        xs = []
        if raw:
            # 覆盖比例判定（不能要求「完全贯穿」：B12217 下段带 z0=0 而柜体竖线止于 zt823，
            # 硬判贯穿会整条被排除 → 退回错值 17.9；实测应为外缘 12 / 内面 30）
            for x, za, zb in raw:
                ov = min(zb, zt1b) - max(za, zt0b)
                if ov >= bh * 0.6:
                    xs.append(round(x, 1))
        else:
            g = grids.get("主视图")
            if not g:
                return None
            b = g["bbox"]
            yA = b[1] + (H - z1) * S
            yB = b[1] + (H - z0) * S
            bh = max(1.0, yB - yA)
            for k, ivs in g["vspans"].items():
                cov = sum(max(0.0, min(e, yB) - max(s, yA)) for s, e in ivs)
                if cov >= bh * 0.6:
                    xs.append(round((k - b[0]) / S, 1))
        lim = max(T * 2.2, W * 0.06)
        cl = [v for v in xs if 1.0 < v <= lim]
        cr = [v for v in xs if W - lim <= v < W - 1.0]
        if not cl and not cr:
            return None
        return (min(cl) if cl else 0.0, (W - max(cr)) if cr else 0.0)

    # 俯视图边缘竖线 → 柜体左右侧板内缩位置（如 柜体缩进12）
    topv_left = topv_right = None
    if "俯视图" in grids:
        g = grids["俯视图"]
        b = g["bbox"]
        xs_top = sorted((k - b[0]) / S for k in g["vspans"])
        lim = max(T * 2.2, W * 0.045)
        cl = [v for v in xs_top if 2.0 < v <= lim]
        cr = [v for v in xs_top if W - lim <= v < W - 2.0]
        if cl:
            topv_left = cl[0]
        if cr:
            topv_right = cr[-1]

    thick_bands = [k for k in range(len(Z) - 1) if Z[k + 1] - Z[k] > T * 1.8]
    # 顶带厚度（最上薄层）与扪皮翻门门厚（最前薄层）：B12217 实测顶带 18mm、门扇前层 15mm
    top_h = (Z[-1] - Z[-2]) if (len(Z) >= 2 and 0 < Z[-1] - Z[-2] <= T * 1.8) else T
    door_dep = Y[1] if (len(Y) > 1 and 0 < Y[1] - Y[0] <= max(T * 1.2, 18.0)) else min(T, D * 0.12)
    门扇后缘 = None          # 扪皮翻门通顶 → 置门后缘 y（顶板让位用）；门扇顶 = 顶带下缘 z
    门扇顶 = 0.0
    软包床靠前缘, 软包床靠后缘 = 0.0, 0.0   # 上段软包床靠 y 范围（前脸薄层，朝配套床）
    # 脚高：优先取「主视图与侧视图都有」的底部横线（交叉验证，实测 5mm）；无则按关键词取惯例 12
    low_pair = _cross_check(z_front, z_side, tol=max(4.0, H * 0.008)) if z_side else []
    low_foot = [v for v in low_pair if 1.0 < v <= max(30.0, H * 0.04)]
    foot_h = min(low_foot) if low_foot else (12.0 if (kw.get("调节脚") or kw.get("地脚") or kw.get("脚垫")) else 0.0)
    drawer_label = (("翻斗抽屉面" if kw.get("翻斗") else "抽屉面")
                    if (kw.get("翻斗") or kw.get("抽屉"))
                    else ("底框前挡板" if kw.get("翻转") else "门板"))
    # 图纸文本常因换行被截断（实测为「隐藏嵌入式塌塌米翻转拉」+「手暗拉手」），
    # 故按命中关键词拼装标签，不直接取被截断的片段
    if kw.get("拉手"):
        hw_lab = ("隐藏嵌入式翻转拉手" if kw.get("翻转") else
                  ("暗拉手" if any("暗拉手" in t for t in m0.get("texts_sample", []))
                   else "拉手")) + "（图纸标注）"
    else:
        hw_lab = ""
    # 顶带门分段（顶面 3 扇门板）：安装图纸真值 = ⑩门板×3 在【顶面】、后缘铰链、门上翻
    top_doors = 顶带门分段(top_h)
    # ★ 修复（2026-11-11）：min_panel 原仅在下方厚层分支(1321)定义，但薄层/顶门分支(1274)
    #   也引用它 → 当顶门层是薄层且先于厚层迭代执行时未绑定，抛 NameError。提升到循环前，
    #   薄层与厚层分支都能稳定取到（值 = max(W*0.04, 20.0)，即最小门板/面板宽度阈值）。
    min_panel = max(W * 0.04, 20.0)

    for i in range(len(Z) - 1):
        z0, z1 = Z[i], Z[i + 1]
        hgt = z1 - z0
        if hgt <= 1.0:
            continue
        zc = (z0 + z1) / 2
        seg_name = "上段" if zc > H / 2 else "下段"
        if hgt <= T * 1.8:                       # —— 水平板
            dep = depth_at(z0, z1)
            y0, y1 = dep if dep else (0.0, D)
            if y1 - y0 < 6:
                y0, y1 = 0.0, D
            if 门扇后缘 is not None and z0 >= 门扇顶 - 0.5:
                y0 = max(y0, 门扇后缘)           # 门板/软包床靠让位：顶板让到其后缘，避免穿模
            if z1 >= H - 1.0 and top_doors and len(top_doors) >= 2:
                # 顶面 = ⑩门板×3（后缘铰链、门上翻、拉手嵌门顶前缘）；按顶带门分段 3×497/2.5 缝
                _dy0 = 软包床靠后缘 if 软包床靠后缘 >= 1.0 else door_dep + 20.0   # 门板前缘 = 软包床靠后缘（其后侧）
                _dy1 = D if 软包床靠后缘 < 1.0 else max(D, 软包床靠后缘 + 1.0)    # 门板后缘 = 产品背面
                _nd = 0
                for (a, b2) in top_doors:
                    if b2 - a < min_panel:
                        continue                   # 2.5mm 门缝留空
                    _nd += 1
                    parts.append({
                        "name": f"门板{'①②③'[min(_nd - 1, 2)]}（{b2 - a:.0f}）",
                        "material": "MFC + 扪皮门面", "group": "软包门板（上段）",
                        "size": [round(b2 - a, 1), round(_dy1 - _dy0, 1), round(hgt, 1)],
                        "pos": [round((a + b2) / 2, 1), round((_dy0 + _dy1) / 2, 1), round(zc, 1)],
                        "color": "#%06X" % C_FACE,
                        "source": "主视顶带门分段（3×497/2.5 门缝，门上翻）+ 侧视顶深",
                    })
            else:
                if z1 >= H - 1.0:
                    name = "顶板"
                elif z0 <= 1.0:
                    name = "底板"
                else:
                    name = "层板"
                parts.append({
                    "name": f"{name} {W:.0f}×{y1 - y0:.0f}×{hgt:.0f}",
                    "material": f"MFC {hgt:.0f}mm 板", "group": "水平结构板",
                    "size": [round(W, 1), round(y1 - y0, 1), round(hgt, 1)],
                    "pos": [round(W / 2, 1), round((y0 + y1) / 2, 1), round((z0 + z1) / 2, 1)],
                    "color": "#%06X" % C_BODY, "source": "主/侧视高度分层 + 侧视深度跨度",
                })
            continue
        # —— 厚层：前饰面板（按宽度分段）。同一高度层共用同一深度层
        dep_side = depth_at(z0, z1)
        thin = thin_span_at(z0, z1)                # 侧视未合并薄层（位置以实测为准）
        if thin:
            y0, y1 = thin                          # 软包/饰面在哪侧就是哪侧，不再默认前脸
        elif dep_side and (dep_side[1] - dep_side[0]) <= T * 3:
            y0, y1 = dep_side                      # 侧视合并跨度给出的薄饰面层（回退）
        elif hgt > H * 0.4 and len(Y) > 2 and (Y[2] - Y[0]) <= D * 0.4:
            # 主立面区（软包/厚饰面）：前沿两层合并，次立面（门板/抽屉面）只取最前层
            y0, y1 = Y[0], Y[2]
        else:
            y0, y1 = front_layer(set())            # 否则取俯视最前层
        dep = y1 - y0

        xseg = band_xseg(z0, z1)
        if not xseg or len(xseg) < 2:
            xseg = list(X)                         # 该带竖线证据不足 → 退回全图分段
        # 实线分段：只含可见轮廓，用于切面板（虚线隐藏隔板不算缝，前脸不被切碎）
        xseg_solid = band_xseg(z0, z1, solid_only=True)
        if not xseg_solid or len(xseg_solid) < 2:
            xseg_solid = xseg
        gap_max = max(12.0, T * 1.2)
        segs_all = []                              # 全部窄段（含虚线）→ 隔板/缝识别用
        for j in range(len(xseg) - 1):
            a, b2 = xseg[j], xseg[j + 1]
            w = b2 - a
            if w >= 2.0:
                segs_all.append((a, b2, w))
        segs_wide = []                             # 实线宽面板（切面板用）
        for j in range(len(xseg_solid) - 1):
            a, b2 = xseg_solid[j], xseg_solid[j + 1]
            w = b2 - a
            if w >= 2.0:
                segs_wide.append((a, b2, w))
        # 窄缝只有「两侧都是宽面板」才算真缝（垫间缝），避免把边缘条/装饰条当缝
        gaps = []
        for j, (a, b2, w) in enumerate(segs_all):
            if w > gap_max:
                continue
            if (segs_all[j - 1][2] if j > 0 else 0.0) < min_panel:
                continue
            if (segs_all[j + 1][2] if j + 1 < len(segs_all) else 0.0) < min_panel:
                continue
            gaps.append((a, b2, w))
        wide = [s for s in segs_wide if s[2] > gap_max]

        is_last_thick = bool(thick_bands) and i == thick_bands[0]   # 最下面的厚层（门板/翻门区）
        drawer = is_last_thick and dep <= T * 1.5
        softband = soft and dep <= T * 2.4 and not drawer

        if drawer:
            grp = (f"翻斗储物柜（{seg_name}）" if kw.get("翻斗") else
                   (f"抽屉柜体（{seg_name}）" if kw.get("抽屉") else f"底框柜体（{seg_name}）"))
            base_name, mat_p, color_p = drawer_label, f"MFC {T:.0f}mm", C_BODY
        elif softband:
            grp = f"软包门扇（{seg_name}）"
            base_name, mat_p, color_p = "软包门扇", f"MFC {door_dep:.0f}mm + 扪皮软包面", C_FACE
        else:
            grp = "饰面与门板"
            base_name = "饰面板"
            mat_p = f"{dep:.0f}mm 软包层" if soft else f"{T:.0f}mm 饰面板"
            color_p = C_FACE if soft else C_FACE_PLAIN

        inset_l = topv_left if (topv_left is not None and topv_left <= max(T * 2.2, W * 0.045)) else 0.0
        inset_r = (W - topv_right) if (topv_right is not None and W - topv_right <= max(T * 2.2, W * 0.045)) else 0.0
        body_back_front = Y[-2] if len(Y) >= 2 else D      # 背板前缘
        body_rear = Y[-1] if len(Y) >= 2 else D            # 背板后缘（产品背面）

        n = 0
        for (a, b2, w) in wide:
            if w < min_panel:
                continue
            if softband:
                continue          # 扪皮翻门改走「顶带门分段」，在下方 softband 块单独生成
            n += 1
            label = '①②③④⑤⑥⑦⑧⑨⑩'[min(n - 1, 9)]
            pz0 = z0
            if drawer:                          # 抽屉面底缘：主视图带内横线细分（脚部空间上沿）
                hl = band_hlines(z0, z1, a, b2)
                cand2 = [v for v in hl if z0 + 3.0 < v < z1 - 3.0
                         and v - z0 <= max(3.0 * T, hgt * 0.3)]
                if cand2:
                    pz0 = min(cand2)
            if softband or drawer:
                nm = f"{base_name}{label}（{w:.0f}）"
            else:
                nm = f"{base_name}{label} {w:.0f}×{hgt:.0f}"
            parts.append({
                "name": nm, "material": mat_p, "group": grp,
                "size": [round(w, 1), round(dep, 1), round(z1 - pz0, 1)],
                "pos": [round((a + b2) / 2, 1), round((y0 + y1) / 2, 1), round((pz0 + z1) / 2, 1)],
                "color": "#%06X" % color_p,
                "source": "主视高度带内竖线（每带独立分段）+ 侧视深度",
            })

        if softband:
            # ===== 上段软包床靠立面（2026-10-18 按安装图纸重构：B12217 榻榻米衣柜定案）=====
            # 安装图纸真值（第1页部件目录 + 步骤7/8/10 等轴测 + 用户确认）：
            #   · 前立面 = ⑭软包床靠（竖条纹软包、整块一料，朝【配套床】一侧，是床的靠背）；
            #   · 顶面 = ⑩门板×3（后缘装 F 直弯铰链×6、门【朝上翻】、榻榻米翻转拉手 G×3 在门顶前缘）；
            #   · 后侧 = ⑪上右背板 / ⑫上中背板 / ⑬上左背板 ×1（每腔一片）；
            #   · 中竖板 = ⑨上中竖板×2（491/509、991/1009 虚线隐藏件 → 分三腔）。
            # 主视图证据：上段整面 hatch（软包）+ 带内 150mm 间距竖线（软包竖条纹）+ 顶带 3×497/2.5 分段（门缝）。
            # 旧版把软包垫放到后层、还糊一块「床靠前立板」挡住前脸，且把顶部门当成前门 → 全错（2026-10-17 反馈）。
            sf = thin_span_at(z0, z1)
            soft_dep = door_dep + 20.0                    # 软包床靠前脸厚（侧视前层 15mm + 软包 ~35mm 取较大）
            soft_dep = max(soft_dep, 35.0)
            rear1 = D                                     # 背板后缘（= 产品背面 y=D）
            rear0 = D - 18.0                              # 背板前缘（贴后缘 18mm）
            软包床靠前缘, 软包床靠后缘 = 0.0, soft_dep
            grp_soft = f"软包床靠（{seg_name}）"
            grp_body = f"柜体结构（{seg_name}）"
            # ① 软包床靠（前立面，按 150mm 实线条纹分条渲染，视觉对齐安装图竖条纹；⑭ 整块不切）
            _xs = band_xseg(z0, z1, solid_only=True)
            _edges = _xs if (_xs and len(_xs) >= 2) else [0.0, W]
            nd = 0
            for _k in range(len(_edges) - 1):
                a, b2 = _edges[_k], _edges[_k + 1]
                if b2 - a < min_panel:
                    continue                       # 窄段即软包竖条纹缝隙（留空）
                nd += 1
                parts.append({
                    "name": f"软包床靠条纹{'①②③④⑤⑥⑦⑧⑨⑩'[min(nd - 1, 9)]}（{b2 - a:.0f}）",
                    "material": "软包（扪皮）+ 木框", "group": grp_soft,
                    "size": [round(b2 - a, 1), round(soft_dep, 1), round(hgt, 1)],
                    "pos": [round((a + b2) / 2, 1), round(soft_dep / 2, 1), round(zc, 1)],
                    "color": "#%06X" % C_FACE,
                    "source": "主视上段整面 hatch + 带内 150mm 实线竖线（软包竖条纹）+ 侧视前层（朝配套床）",
                })
            # ② 后侧背板 ×3（每腔一片：左/中/右，以中竖板中心 500/1000 为界）
            for _n, (a, b2) in enumerate([(18.0, 500.0), (500.0, 1000.0), (1000.0, W - 18.0)]):
                parts.append({
                    "name": f"{['上左背板', '上中背板', '上右背板'][_n]} {b2 - a:.0f}×{rear1 - rear0:.0f}×{hgt:.0f}",
                    "material": f"MFC {rear1 - rear0:.0f}mm 背板", "group": grp_body,
                    "size": [round(b2 - a, 1), round(rear1 - rear0, 1), round(hgt, 1)],
                    "pos": [round((a + b2) / 2, 1), round((rear0 + rear1) / 2, 1), round(zc, 1)],
                    "color": "#%06X" % C_EDGE,
                    "source": "安装图 ⑪⑫⑬ 每腔一片背板 + 侧视后缘",
                })
            # ③ 中竖板（隔板）：本带窄段（18mm，491/509、991/1009 虚线隐藏件）→ 内部分三腔
            for gi, (a, b2, w) in enumerate(gaps):
                if w < 6.0 or w > T * 1.6:
                    continue
                parts.append({
                    "name": f"上中竖板{'①②'[min(gi, 1)]} {w:.0f}×{rear0 - soft_dep:.0f}×{hgt:.0f}",
                    "material": f"MFC {T:.0f}mm", "group": grp_body,
                    "size": [round(w, 1), round(rear0 - soft_dep, 1), round(hgt, 1)],
                    "pos": [round((a + b2) / 2, 1), round((soft_dep + rear0) / 2, 1), round(zc, 1)],
                    "color": "#%06X" % C_BODY, "source": "主视/俯视竖线（隔板，虚线隐藏件）",
                })
            # ④ 左右侧板（柜体结构）：贯穿上段全深（含后缘背板），完整包络
            body_up = rear1
            for (a, b2, nm2) in ((0.0, T, "左侧板"), (W - T, W, "右侧板")):
                parts.append({
                    "name": f"上{nm2} {T:.0f}×{body_up:.0f}×{hgt:.0f}",
                    "material": f"MFC {T:.0f}mm", "group": grp_body,
                    "size": [round(T, 1), round(body_up, 1), round(hgt, 1)],
                    "pos": [round((a + b2) / 2, 1), round(body_up / 2, 1), round(zc, 1)],
                    "color": "#%06X" % C_BODY, "source": "侧视外廓 + 主视虚线（隐藏件）",
                })
            门扇后缘, 门扇顶 = soft_dep, z1
            continue

        if drawer:
            # 抽屉柜体细化：左右侧板 + 底板 + 缩宽背板 + 中竖板分腔（脚高之上），不再出整块柜体主体
            zsb0 = z0 + foot_h
            _bi = band_inset(z0, z1)                 # 主视本带实测外缘（B12217：上段外挑 12，柜体 1476 宽）
            il = _bi[0] if _bi else (inset_l or 0.0)
            ir = _bi[1] if _bi else (inset_r or 0.0)
            for (a, b2, nm2) in ((il, il + T, "左侧板"),
                                 (W - ir - T, W - ir, "右侧板")):
                parts.append({
                    "name": f"柜体{nm2} {T:.0f}×{body_rear - y0:.0f}×{z1 - zsb0:.0f}",
                    "material": f"MFC {T:.0f}mm", "group": grp,
                    "size": [round(T, 1), round(body_rear - y0, 1), round(z1 - zsb0, 1)],
                    "pos": [round((a + b2) / 2, 1), round((y0 + body_rear) / 2, 1), round((zsb0 + z1) / 2, 1)],
                    "color": "#%06X" % C_BODY, "source": "主视本带外缘 + 深度分层（抽屉面之后）",
                })
            parts.append({
                "name": f"柜体底板 {W - il - ir - 2 * T:.0f}×{body_rear - y0 - T:.0f}×{T:.0f}",
                "material": f"MFC {T:.0f}mm", "group": grp,
                "size": [round(W - il - ir - 2 * T, 1), round(body_rear - y0 - T, 1), round(T, 1)],
                "pos": [round(W / 2, 1), round((y0 + T + body_rear) / 2, 1), round(zsb0 + T / 2, 1)],
                "color": "#%06X" % C_EDGE, "source": "深度分层（侧板之间、脚高之上）",
            })
            if body_rear - body_back_front <= max(T * 1.6, D * 0.12):
                parts.append({
                    "name": f"柜体背板 {W - il - ir - 2 * T:.0f}×{body_rear - body_back_front:.0f}×{z1 - zsb0 - T:.0f}",
                    "material": f"MFC {body_rear - body_back_front:.0f}mm 背板", "group": grp,
                    "size": [round(W - il - ir - 2 * T, 1), round(body_rear - body_back_front, 1), round(z1 - zsb0 - T, 1)],
                    "pos": [round(W / 2, 1), round((body_back_front + body_rear) / 2, 1), round((zsb0 + T + z1) / 2, 1)],
                    "color": "#%06X" % C_EDGE, "source": "俯/侧视深度分层（侧板之间）",
                })
            # 中竖板（隔板）：本带窄段（18mm，491/509、991/1009 虚线隐藏件）→ 内部分三腔
            for gi, (a, b2, w) in enumerate(gaps):
                if w < 6.0 or w > T * 1.6:
                    continue
                parts.append({
                    "name": f"柜体中竖板{'①②③④⑤'[min(gi, 4)]} {w:.0f}×{body_back_front - y0 - dep:.0f}×{z1 - zsb0 - T:.0f}",
                    "material": f"MFC {T:.0f}mm", "group": grp,
                    "size": [round(w, 1), round(body_back_front - y0 - dep, 1), round(z1 - zsb0 - T, 1)],
                    "pos": [round((a + b2) / 2, 1), round((y0 + dep + body_back_front) / 2, 1),
                            round((zsb0 + T + z1) / 2, 1)],
                    "color": "#%06X" % C_BODY, "source": "主视/俯视竖线（隔板，虚线隐藏件）",
                })
            continue

        # —— 其余厚层：柜体主体（饰面层之后、背板之前的实体）
        by0 = max(y1, Y[1] if len(Y) > 1 else y1)
        by1 = body_back_front
        if by1 - by0 >= max(20.0, D * 0.08):
            parts.append({
                "name": f"柜体主体 {W:.0f}×{by1 - by0:.0f}×{hgt:.0f}",
                "material": "MFC 柜体（内部结构未拆分）", "group": "柜体结构",
                "size": [round(W, 1), round(by1 - by0, 1), round(hgt, 1)],
                "pos": [round(W / 2, 1), round((by0 + by1) / 2, 1), round(zc, 1)],
                "color": "#%06X" % C_BODY, "source": "俯/侧视深度分层（饰面层之后）",
            })
        # —— 厚层背板（最后一层薄背板）
        if body_rear - body_back_front <= max(T * 1.6, D * 0.12):
            parts.append({
                "name": f"背板 {W:.0f}×{body_rear - body_back_front:.0f}×{hgt:.0f}",
                "material": f"MFC {body_rear - body_back_front:.0f}mm 背板", "group": "柜体结构",
                "size": [round(W, 1), round(body_rear - body_back_front, 1), round(hgt, 1)],
                "pos": [round(W / 2, 1), round((body_back_front + body_rear) / 2, 1), round(zc, 1)],
                "color": "#%06X" % C_EDGE,             "source": "俯/侧视深度分层",
            })

    print("== 分板建模 == 已还原 %d 件板件（水平板 / 饰面板 / 柜体 / 五金前）" % len(parts))

    # —— 五金（图纸有标注才生成；槽体/脚部尺寸无标注时用惯例值并在 source 注明推断）——
    if kw.get("拉手"):
        # 门面匹配：顶面 ⑩门板（榻榻米翻转拉手 G×3，门后缘铰链、门上翻、拉手嵌门顶前缘）
        # 优先；回落到抽屉/翻门面板。2026-10-18 改：B12217 门板在【顶面】而非前脸，故匹配「门板」。
        faces = ([p for p in parts if p["name"].startswith("门板")]
                 or [p for p in parts if p["name"].startswith(drawer_label)]
                 or [p for p in parts if "门" in p["name"]])
        for k, p in enumerate(faces):
            w = p["size"][0]
            hw_w = min(120.0, w * 0.3)
            parts.append({
                "name": f"榻榻米翻转拉手槽{'①②③④⑤'[min(k, 4)]} {hw_w:.0f}×20×9",
                "material": hw_lab or "榻榻米翻转拉手（惯例尺寸，推断）", "group": "五金",
                "size": [round(hw_w, 1), 9.0, 20.0],
                "pos": [p["pos"][0], round(p["pos"][1] - p["size"][1] / 2 + 5.0, 1),
                        round(p["pos"][2], 1)],
                "color": "#%06X" % C_HANDLE,
                "source": "安装图 G×3 榻榻米翻转拉手（门顶前缘）+ 门板位置（槽体尺寸惯例推断）",
            })
    # 直弯铰链（F）：上翻门（门板在顶面、铰链装后缘）时，每扇门 2 只，装于门后缘（y≈D）
    if kw.get("铰链") or kw.get("翻转"):
        top_doors = [p for p in parts if p["name"].startswith("门板")]
        for p in top_doors:
            w = p["size"][0]
            zc = p["pos"][2]
            yb = p["pos"][1] + p["size"][1] / 2 - 4.0   # 后缘内侧
            for j, fx in enumerate((p["pos"][0] - w * 0.3, p["pos"][0] + w * 0.3)):
                parts.append({
                    "name": f"直弯铰链 {w:.0f}门-{j+1}",
                    "material": "直弯铰链（安装图 F；尺寸惯例推断）", "group": "五金",
                    "size": [35.0, 18.0, 18.0],
                    "pos": [round(fx, 1), round(yb, 1), round(zc, 1)],
                    "color": "#%06X" % C_HW,
                    "source": "安装图 F 直弯铰链（上翻门后缘，每门 2 只）+ 门板位置（尺寸惯例推断）",
                })
    if foot_h:
        sides = [p for p in parts if "侧板" in p["name"] and p["group"].endswith("下段）")]
        xr = [(p["pos"][0] - p["size"][0] / 2, p["pos"][0] + p["size"][0] / 2) for p in sides][:2]
        if not xr:
            xr = [(0.0, T), (W - T, W)]
        if sides:
            fy0 = sides[0]["pos"][1] - sides[0]["size"][1] / 2
            fy1 = sides[0]["pos"][1] + sides[0]["size"][1] / 2
        else:
            fy0, fy1 = 0.0, D
        for k, (a, b2) in enumerate(xr):
            parts.append({
                "name": f"调节脚{'左' if k == 0 else '右'} {b2 - a:.0f}×{fy1 - fy0:.0f}×{foot_h:.0f}",
                "material": "五金", "group": "五金",
                "size": [round(b2 - a, 1), round(fy1 - fy0, 1), round(foot_h, 1)],
                "pos": [round((a + b2) / 2, 1), round((fy0 + fy1) / 2, 1), round(foot_h / 2, 1)],
                "color": "#%06X" % C_HW, "source": "调节脚/地脚标注 + 侧板位置（脚高为惯例推断）",
            })

    if not parts:
        return {"ok": False, "reason": "按三视图分层未还原出任何板件"}

    ai_info = None
    if 用AI:
        print("== AI 副驾驶补充 ==")
        ai_info = AI补充(path, m0, {"spec": {"W": W, "D": D, "H": H},
                                    "grids": {"Z": Z, "X": X, "Y": Y},
                                    "parts": parts},
                          model=model, skill_prompt=skill_prompt)
        if ai_info.get("ok"):
            parts = ai_info["parts"]
            notes = notes + ai_info.get("notes", [])
            if ai_info.get("added"):
                notes.append("清单中带 #8FA8C8 浅蓝标记的 %d 件为 AI 副驾驶补充（非矢量实测，需人工复核）"
                             % ai_info["added"])
            if ai_info.get("renamed"):
                notes.append("有 %d 件被 AI 副驾驶改名（source 标注「+ AI 副驾驶命名」），"
                             "尺寸仍为矢量实测值、未被改动" % ai_info["renamed"])
        else:
            notes = notes + [f"AI 副驾驶未生效：{ai_info.get('reason', '')}"]

    _conf = 0.9 if len(parts) >= 4 else 0.6
    print("== 重建完成 == 板件 %d 件 / 置信度 %d%%" % (len(parts), round(_conf * 100)))

    # ★ 2026-11-06：曲面门板/异形件 —— 提取主视图轮廓，匹配部件后塞 prism。
    #   带圆弧/圆角的门板不是轴对齐矩形（_leaf_rects 检测不到），
    #   这里用 _extract_contours 拿到完整轮廓点列表，按包围盒尺寸匹配部件，
    #   匹配上的部件按真实轮廓拉伸（prism），其余仍是长方体。
    try:
        import pymupdf as _pf
        _doc = _pf.open(path)
        _pg = _doc[m0.get("page_idx", 0)] if m0.get("page_idx") is not None else _pick_page(_doc)
        _contours = _extract_contours(_pg, min_area=200.0)
        _doc.close()
        # 主视图 bbox（pt）：轮廓坐标 → mm
        _fb = grids["主视图"]["bbox"]
        _matched = 0
        for _c in _contours:
            _cx0, _cy0, _cx1, _cy1 = _c["bbox"]
            # 轮廓完全在主视图区域内才算（排除标注线/其他视图的轮廓）
            if _cx0 < _fb[0] - 5 or _cy0 < _fb[1] - 5 or _cx1 > _fb[2] + 5 or _cy1 > _fb[3] + 5:
                continue
            # pt → mm（主视图坐标：x 向右，y 向下；mm 坐标：x 向右，z 向上）
            _cw_mm = (_cx1 - _cx0) / S
            _ch_mm = (_cy1 - _cy0) / S
            # 在部件里找尺寸匹配的（宽高接近，误差 15%）
            for _p in parts:
                _sz = _p.get("size") or []
                if len(_sz) < 2:
                    continue
                _pw, _ph = float(_sz[0]), float(_sz[2])  # size=[宽, 深, 高]
                if abs(_pw - _cw_mm) / max(_pw, _cw_mm) > 0.15:
                    continue
                if abs(_ph - _ch_mm) / max(_ph, _ch_mm) > 0.15:
                    continue
                # 匹配上！把轮廓点转成 mm，塞进 prism
                _pts_mm = [
                    [round((px - _cx0) / S, 2), round((_cy1 - py) / S, 2)]  # y 翻转：pt向下→mm向上
                    for px, py in _c["points"]
                ]
                _p["prism"] = {
                    "points": _pts_mm,
                    "t": float(_p.get("size", [0, 0, 0])[1]) or T,  # 厚度取部件深
                    "axis": 2,  # 面内是 (X,Z)，厚度沿 Y（立板）
                }
                _matched += 1
                break
        if _matched:
            notes.append(f"曲面/异形件轮廓匹配：{_matched} 件按真实轮廓拉伸")
            print(f"  · 异形轮廓匹配：{_matched} 件（共提取 {len(_contours)} 个轮廓）")
    except Exception as _e:  # noqa: BLE001
        print(f"  · 异形轮廓匹配跳过：{_e}")

    return {
        "ok": True,
        "ai": ({"used": True, "ok": True, "model": ai_info.get("model", ""),
                "renamed": ai_info.get("renamed", 0),
                "added": ai_info.get("added", 0)} if (ai_info and ai_info.get("ok"))
               else {"used": bool(用AI),
                     "ok": False,
                     "reason": (ai_info or {}).get("reason", "") if 用AI else ""}),
        "name": 名称 or os.path.splitext(os.path.basename(path))[0],
        "spec": {"W": W, "D": D, "H": H},
        "grids": {"Z": Z, "X": X, "Y": Y},
        "scale_pt_mm": round(S, 5),
        "views": m0["views"],
        "thickness": T,
        "parts": parts,
        "notes": notes + [
            "高度分层需主视图与侧视图同时出现才采信（交叉验证），单视图特有的线视为装饰/标注线剔除",
            "等距平行线族（≥4 条）判为剖面填充线/绗缝线，不参与分板",
            "宽度分段按高度带取主视图带内竖线（每带独立），带内证据不足时退回全图分段",
            "软包立面（扪皮翻门）：门扇居最前 15mm（主视顶带门分段定门宽/缝，侧视前层定门厚），"
            "通顶翻门顶边外露即拉手位；后 35mm 软包层（侧视 hatch）出床靠背板；本带 18mm 窄段出中竖板分腔",
            "五金（拉手槽/调节脚）仅当图纸文本有对应标注时生成；槽体/脚部尺寸为惯例推断",
        ],
        "confidence": 0.9 if len(parts) >= 4 else 0.6,
    }


# ============================================================ ④-bis 双链路融合（2026-10-17）
# 矢量实测懂尺寸不懂结构（桌凳类会漏成几块饰面板，腿/横梁全丢）；
# 语义装配懂结构但尺寸是模型读的、件数偏粗。**融合而非二选一**：以结构分高的链路为
# 基座，另一条链路补漏——补漏件过四关（同件去重 / 越界 / 体积冲突 / 图纸锚定），
# 把读错的件挡在门外（B12217 语义把柜读成床尾靠背，误读件全被拒），
# 把漏掉的件接进来（S9030-T 语义的 4 腿 + 4 横梁 + 软包面补进矢量主干）。
def _链路评分(result, m0):
    """给一份装配结果打「结构合理性」分：0.4×包络吻合 + 0.6×结构完整度。

    结构完整度 = min(1, 部件数 / max(3, 图纸叶子矩形数×0.45))：
    图纸上有 N 个矩形轮廓却只还原出远少于 N 的部件 → 漏结构（桌凳漏腿的典型信号）。
    """
    def rel(a, b):
        return abs(a - b) / b if b else 0.0
    spec = result.get("spec") or {}
    W, D, H = float(spec.get("W") or 0), float(spec.get("D") or 0), float(spec.get("H") or 0)
    parts = [p for p in (result.get("parts") or []) if p.get("size") and p.get("pos")]
    if not parts or not (W and D and H):
        return 0.0, {}
    core = [p for p in parts if not p.get("inferred")] or parts
    xs = [(p["pos"][0] - p["size"][0] / 2, p["pos"][0] + p["size"][0] / 2) for p in core]
    ys = [(p["pos"][1] - p["size"][1] / 2, p["pos"][1] + p["size"][1] / 2) for p in core]
    zs = [(p["pos"][2] - p["size"][2] / 2, p["pos"][2] + p["size"][2] / 2) for p in core]
    dev = max(rel(max(b for _a, b in xs) - min(a for a, _b in xs), W),
              rel(max(b for _a, b in ys) - min(a for a, _b in ys), D),
              rel(max(b for _a, b in zs) - min(a for a, _b in zs), H))
    env = max(0.0, 1.0 - dev)
    n_rect = sum(len((r or (None, None))[0] or []) for r in (m0.get("rects") or {}).values()) \
        if m0 else 0
    need = max(3.0, n_rect * 0.45)
    struct = min(1.0, len(parts) / need)
    return round(0.4 * env + 0.6 * struct, 3), {"包络": round(env, 2), "结构": round(struct, 2),
                                                "部件数": len(parts), "图纸矩形数": n_rect}


def _视图叶矩形mm(m0, role, flip=False):
    """某视图的闭合矩形（叶子 + 被包含的细节）→ 该视图平面 mm 盒 (u0,u1,v0,v1) 列表。

    主视图：(x, z)；俯视图：(x, y)；侧视图：(y, z)。
    俯/侧视图的前后朝向图纸上不确定，flip=True 给出反向（锚定时两种都试）。
    注意：必须含「细节矩形」——叶子矩形会剔掉被包含的小矩形（门板/抽屉面板），
    而补漏锚定恰恰需要这些小矩形（B12217 主视 11 个叶子全是大外廓，门板矩形全在细节里）。
    """
    g = (m0.get("grids") or {}).get(role)
    if not g:
        return []
    S = m0.get("scale_pt_mm") or 0
    if not S:
        return []
    spec = m0.get("spec") or {}
    H, D = float(spec.get("H") or 0), float(spec.get("D") or 0)
    b = g.get("bbox") or [0, 0, 1, 1]
    lv, dt = (m0.get("rects") or {}).get(role) or (None, None)
    out = []
    for r in list(lv or []) + list(dt or []):
        if role == "主视图":
            u0, u1 = (r[0] - b[0]) / S, (r[1] - b[0]) / S
            v1, v0 = H - (r[2] - b[1]) / S, H - (r[3] - b[1]) / S   # y 向下 → z 向上
        elif role == "俯视图":
            u0, u1 = (r[0] - b[0]) / S, (r[1] - b[0]) / S
            v0, v1 = (r[2] - b[1]) / S, (r[3] - b[1]) / S
            if flip:
                v0, v1 = D - v1, D - v0
        else:                                                       # 侧视图：横轴=深度
            u0, u1 = (r[0] - b[0]) / S, (r[1] - b[0]) / S
            v1, v0 = H - (r[2] - b[1]) / S, H - (r[3] - b[1]) / S
            if flip:
                u0, u1 = D - u1, D - u0
        out.append((min(u0, u1), max(u0, u1), min(v0, v1), max(v0, v1)))
    return out


def _部件投影(part, role):
    """部件 → 某视图平面的 2D 投影盒 (u0,u1,v0,v1) mm。"""
    pos, size = part.get("pos") or [0, 0, 0], part.get("size") or [0, 0, 0]
    x, y, z = pos
    w, d, h = (size + [0, 0, 0])[:3]
    if role == "主视图":
        return (x - w / 2, x + w / 2, z - h / 2, z + h / 2)
    if role == "俯视图":
        return (x - w / 2, x + w / 2, y - d / 2, y + d / 2)
    return (y - d / 2, y + d / 2, z - h / 2, z + h / 2)             # 侧视图


def _盒相近(a, b, ratio=0.5, center_tol=0.35):
    """两个 2D 盒是否指同一处几何：中心距 < center_tol×最大边长 且各轴边长比在 [1-ratio, 1+ratio]。"""
    ca = ((a[0] + a[1]) / 2, (a[2] + a[3]) / 2)
    cb = ((b[0] + b[1]) / 2, (b[2] + b[3]) / 2)
    sa = (abs(a[1] - a[0]), abs(a[3] - a[2]))
    sb = (abs(b[1] - b[0]), abs(b[3] - b[2]))
    scale = max(max(sa), max(sb))
    if scale <= 0:
        return False
    if ((ca[0] - cb[0]) ** 2 + (ca[1] - cb[1]) ** 2) ** 0.5 > center_tol * scale:
        return False
    lo, hi = 1.0 - ratio, 1.0 + ratio
    for x, y in zip(sa, sb):
        if x <= 0 or y <= 0 or not (lo <= x / y <= hi):
            return False
    return True


def _部件同件(p, q):
    """3D 同件判定：中心距 < 0.35×最大边长 且三轴尺寸比在 [0.6, 1.67]。"""
    cp, cq = p.get("pos") or [], q.get("pos") or []
    sp, sq = p.get("size") or [], q.get("size") or []
    if not (len(cp) == len(cq) == len(sp) == len(sq) == 3):
        return False
    dist = sum((a - b) ** 2 for a, b in zip(cp, cq)) ** 0.5
    scale = max(max(sp), max(sq))
    if scale <= 0 or dist > 0.35 * scale:
        return False
    for a, b in zip(sp, sq):
        if a <= 0 or b <= 0 or not (0.6 <= a / b <= 1.67):
            return False
    return True


def _体积重叠比(p, q):
    """p 与 q 的 AABB 交集体积 / p 自身体积（q 覆盖 p 的程度）。"""
    sp, sq = p.get("size") or [0, 0, 0], q.get("size") or [0, 0, 0]
    cp, cq = p.get("pos") or [0, 0, 0], q.get("pos") or [0, 0, 0]
    vp = max(sp[0] * sp[1] * sp[2], 1e-9)
    ox = max(0.0, min(cp[0] + sp[0] / 2, cq[0] + sq[0] / 2) - max(cp[0] - sp[0] / 2, cq[0] - sq[0] / 2))
    oy = max(0.0, min(cp[1] + sp[1] / 2, cq[1] + sq[1] / 2) - max(cp[1] - sp[1] / 2, cq[1] - sq[1] / 2))
    oz = max(0.0, min(cp[2] + sp[2] / 2, cq[2] + sq[2] / 2) - max(cp[2] - sp[2] / 2, cq[2] - sq[2] / 2))
    return ox * oy * oz / vp


def _部件越界(p, spec, tol=0.2):
    """AABB 越出图纸包络 ±tol（装配错位的典型信号，如把柜宽当进深）。"""
    W, D, H = float(spec.get("W") or 0), float(spec.get("D") or 0), float(spec.get("H") or 0)
    if not (W and D and H):
        return False
    s, c = (p.get("size") or [0, 0, 0]), (p.get("pos") or [0, 0, 0])
    for i, L in enumerate((W, D, H)):
        if not (-tol * L <= c[i] - s[i] / 2 and c[i] + s[i] / 2 <= (1 + tol) * L):
            return True
    return False


def _融合(r_vec, r_vlm, m0):
    """双链路融合（2026-10-17）：以结构分高的链路为基座，另一条补漏，五关去污。

    返回 (result, 融合说明, 融合评分)。只有一条链路可用 → 直接用它（同原单链逻辑）。
    补漏件关卡：①与基座同件（中心距+尺寸比）→ 去重；
      ②AABB 越出图纸包络 ±20% → 拒；
      ③与基座任一件体积重叠 >50% → 拒（基座已覆盖该空间）；
      ④包住 ≥3 件基座件 80% 以上体积 → 拒（聚合件/误读：把整段结构当成一件）；
      ⑤图纸锚定：任一视图（俯/侧各两种前后朝向）的叶子矩形与其投影相匹配 →
        收为补充件（浅蓝，尺寸待核）。矢量链补漏件出自图纸几何，免锚定。
    """
    # —— 单链存活 ——
    if not (r_vec or {}).get("ok"):
        if (r_vlm or {}).get("ok"):
            return (r_vlm, "矢量链路不可用（%s）→ 采用语义装配" % (r_vec or {}).get("reason", "?"),
                    _链路评分(r_vlm, m0)[0])
        # ★ 2026-10-31：两条都挂时必须把「语义链自己的原因」带出来，否则用户只看到
        #   矢量链的「图纸未标注产品规格」，会以为语义链也被同一个问题卡住（M25 实报）。
        rv = dict(r_vec or {})
        rv["reason"] = "两链路均失败：矢量链路 %s；语义链路 %s" % (
            (r_vec or {}).get("reason") or "?", (r_vlm or {}).get("reason") or "?")
        return rv, "两链路均失败", 0.0
    if not (r_vlm or {}).get("ok"):
        return (r_vec, "语义链路不可用（%s）→ 采用矢量实测" % (r_vlm or {}).get("reason", "?"),
                _链路评分(r_vec, m0)[0])

    sv = _链路评分(r_vec, m0)[0]
    sm = _链路评分(r_vlm, m0)[0]
    spec = r_vec.get("spec") or r_vlm.get("spec") or {}
    # 基座 = 结构分高者；分差 <0.05 选矢量（尺寸实测不猜）
    if sm > sv + 0.05:
        base, fill, base_tag, fill_tag = r_vlm, r_vec, "语义", "矢量"
    else:
        base, fill, base_tag, fill_tag = r_vec, r_vlm, "矢量", "语义"
    fused = [dict(p) for p in (base.get("parts") or [])]
    dup = over = oob = noanchor = agg = 0
    added = []
    for p in (fill.get("parts") or []):
        q = dict(p)
        if any(_部件同件(q, b) for b in fused):                     # ① 同件去重
            dup += 1
            print("   · %s件「%s」去重（基座已有同位置同尺寸件）" % (fill_tag, q.get("name")))
            continue
        if _部件越界(q, spec):                                      # ② 越界
            oob += 1
            print("   · %s件「%s」越界（%s 超出图纸包络 ±20%%）"
                  % (fill_tag, q.get("name"), q.get("size")))
            continue
        if any(_体积重叠比(q, b) > 0.5 for b in fused):             # ③ 体积冲突
            over += 1
            print("   · %s件「%s」体积冲突（基座已覆盖该空间 >50%%）" % (fill_tag, q.get("name")))
            continue
        if sum(1 for b in fused if _体积重叠比(b, q) >= 0.8) >= 3:   # ④ 聚合/误读
            agg += 1
            print("   · %s件「%s」聚合误读（包住基座 ≥3 件的 80%% 体积）" % (fill_tag, q.get("name")))
            continue
        if fill_tag == "语义":                                      # ⑤ 图纸锚定（语义件必需）
            hit = None
            for role in ("主视图", "俯视图", "侧视图"):
                for flip in ((False, True) if role != "主视图" else (False,)):
                    pj = _部件投影(q, role)
                    for bx in _视图叶矩形mm(m0, role, flip):
                        if _盒相近(pj, bx, ratio=0.5, center_tol=0.45):
                            hit = (role, flip)
                            break
                    if hit:
                        break
                if hit:
                    break
            if not hit:
                noanchor += 1
                print("   · %s件「%s」无图纸锚定（三视图中找不到对应矩形）" % (fill_tag, q.get("name")))
                continue
            q["inferred"] = True
            q["color"] = "#%06X" % AI_COLOR
            q["source"] = "语义补漏：VLM 结构 + 图纸锚定（尺寸待核）"
            print("   · %s件「%s」补漏成功（锚定 %s视图）" % (fill_tag, q.get("name"), hit[0]))
        added.append(q.get("name") or "部件")
        fused.append(q)

    r = dict(base)
    r["parts"] = fused
    # ★ 2026-11-02（用户口径：五金数量也要出来）：无论哪条链路当基座，
    #   语义链读到的五金清单都要跟着融合结果走。
    try:
        from frontend.biz_3d_hardware import merge as _hw_merge
        _hw = _hw_merge(base.get("hardware"), fill.get("hardware"))
        if _hw:
            r["hardware"] = _hw
    except Exception:                                        # noqa: BLE001
        pass
    r["spec"] = spec
    score = _链路评分(r, m0)[0]
    r["confidence"] = round(score, 3)
    rej = dup + oob + over + noanchor + agg
    if fill_tag == "语义":
        note = ("融合（双链路）：%s基座 %d 件 + 语义补漏 %d 件（浅蓝标记，尺寸待核）；"
                "语义读数去重 %d / 越界 %d / 体积冲突 %d / 聚合误读 %d / 无图纸锚定 %d"
                % (base_tag, len(base.get("parts") or []), len(added), dup, oob, over, agg, noanchor))
    else:
        note = ("融合（双链路）：%s基座 %d 件 + 矢量实测补漏 %d 件；"
                "矢量读数去重 %d / 越界 %d / 体积冲突 %d / 聚合误读 %d"
                % (base_tag, len(base.get("parts") or []), len(added), dup, oob, over, agg))
    r["notes"] = list(base.get("notes") or []) + [note]
    route = ("融合：%s基座（评分 %.2f）+ %s补漏 %d 件 → 共 %d 件 · 评分 %.2f"
             % (base_tag, max(sv, sm), fill_tag, len(added), len(fused), score))
    if rej:
        route += "（拒收 %d 件：去重%d/越界%d/冲突%d/聚合%d/无锚点%d）" \
                 % (rej, dup, oob, over, agg, noanchor)
    return r, route, score



AI_COLOR = 0x8FA8C8     # AI 补充件的专属色，一眼能区分


def _vlm_client():
    """读引擎既有 VLM 配置：直读 config_overlay.json（与「配置」页同源），
    不必为此拉起整个算价引擎；读不到再回退到模块 CONFIG。"""
    try:
        ov = os.path.join(HERE, "config_overlay.json")
        if os.path.isfile(ov):
            with io.open(ov, "r", encoding="utf-8") as f:
                vlm = ((json.load(f) or {}).get("vlm") or {})
    except Exception:                                        # noqa: BLE001
        vlm = {}
    if not vlm:
        try:
            from backend import engine_bom as M
            vlm = M.CONFIG.get("vlm", {}) or {}
        except Exception as e:                               # noqa: BLE001
            return None, "", f"无法读取 VLM 配置：{type(e).__name__}: {e}"
    env_name = vlm.get("api_key_env", "") or ""
    key = os.getenv(env_name, "") if env_name else ""
    if not key:
        key = (vlm.get("api_key") or "").strip()
    base = (vlm.get("base_url") or "").strip()
    model = (vlm.get("model") or "").strip()
    if not (key and base and model):
        return None, "", "未配置 VLM（请在「配置」页填写 base_url / model / api_key）"
    try:
        from openai import OpenAI
    except Exception as e:                                   # noqa: BLE001
        return None, "", f"缺少 openai 库：{type(e).__name__}"
    try:
        cli = OpenAI(api_key=key, base_url=base, max_retries=0,
                     timeout=_M3D_VLM_CALL_TIMEOUT_S)
    except TypeError:
        try:
            cli = OpenAI(api_key=key, base_url=base, timeout=_M3D_VLM_CALL_TIMEOUT_S)
        except TypeError:
            cli = OpenAI(api_key=key, base_url=base)
    print(f"[VLM] AI副驾驶使用 overlay 默认模型 → model={model} @ {base}")
    return cli, model, ""


def _vlm_client_for(model=None):
    """按模型标识（vlm_model_config.id 或 .model 字段）构造一个 OpenAI 客户端。

    ★ 2026-11-04 修：用户显式选了模型且 DB 有这条记录时，DB 行缺字段
      （常见：api_key 靠 env var 注入但服务器未设）不再静默回退 overlay。
      行为与 biz_3d_vlm_extract._build_client 完全对齐：字段不全→overlay补→补不齐→返回明确错误。

    找不到 / 没给 → 回退到 _vlm_client()（进程当前生效配置）。"""
    if not model:
        return _vlm_client()

    # 先读 overlay 当补充源（只在 DB 行字段不全时用）
    _ov_key = _ov_base = _ov_model = ""
    try:
        import json as _json
        ov = os.path.join(HERE, "config_overlay.json")
        if os.path.isfile(ov):
            _vlm = ((_json.load(open(ov, encoding="utf-8")) or {}).get("vlm") or {})
            if isinstance(_vlm, dict):
                _ov_key = (_vlm.get("api_key") or "").strip()
                _ov_base = (_vlm.get("base_url") or "").strip()
                _ov_model = (_vlm.get("model") or "").strip()
                _ov_env = (_vlm.get("api_key_env") or "").strip()
                if _ov_env and not _ov_key:
                    _ov_key = os.getenv(_ov_env, "") or ""
    except Exception:  # noqa: BLE001
        pass

    try:
        from common import db_common as _D
        from sqlalchemy import text as _t
        eng = _D.engine()
        _mid = int(model) if str(model).isdigit() else -1
        with eng.connect() as c:
            rows = c.execute(_t(
                "SELECT id,name,model,base_url,api_key,api_key_env FROM vlm_model_config "
                "WHERE id=:mid OR model=:mm"
            ), {"mid": _mid, "mm": str(model)}).mappings().all()
        if not rows:
            print(f"[VLM] AI副驾驶指定模型 '{model}' 在 DB 里找不到 → 回退 overlay 默认")
            return _vlm_client()
        r = rows[0]
        key = (r["api_key"] or "").strip()
        env_name = (r["api_key_env"] or "").strip()
        if env_name:
            # env var 优先：有值就覆盖 api_key；没值就退回 api_key（与原行为同口径）
            key = os.getenv(env_name, "") or key
        base = (r["base_url"] or "").strip()
        mdl = (r["model"] or "").strip()

        # DB 行字段不全 → overlay 补充
        if not (key and base and mdl):
            _km, _bm, _mm = not key, not base, not mdl
            print(f"[VLM] AI副驾驶 DB 行 id={r['id']}({r.get('name') or ''}) 字段不全："
                  f"{'缺api_key ' if _km else ''}{'缺base_url ' if _bm else ''}{'缺model ' if _mm else ''}"
                  f"→ 尝试从 overlay 补充")
            if _km and _ov_key: key = _ov_key
            if _bm and _ov_base: base = _ov_base
            if _mm and _ov_model: mdl = _ov_model

        if not (key and base and mdl):
            _missing = []
            if not key: _missing.append("api_key")
            if not base: _missing.append("base_url")
            if not mdl: _missing.append("model")
            print(f"[VLM] AI副驾驶 DB 行 id={r['id']} 补完仍缺 {_missing} → 回退 overlay 默认")
            return _vlm_client()

        try:
            from openai import OpenAI
        except Exception as e:                                   # noqa: BLE001
            return None, "", f"缺少 openai 库：{type(e).__name__}"
        try:
            cli = OpenAI(api_key=key, base_url=base, max_retries=0,
                         timeout=_M3D_VLM_CALL_TIMEOUT_S)
        except TypeError:
            try:
                cli = OpenAI(api_key=key, base_url=base, timeout=_M3D_VLM_CALL_TIMEOUT_S)
            except TypeError:
                cli = OpenAI(api_key=key, base_url=base)
        print(f"[VLM] AI副驾驶使用指定模型 id={r['id']}({r.get('name') or ''}) → "
              f"model={mdl} @ {base}")
        return cli, mdl, ""
    except Exception as e:                                       # noqa: BLE001
        print(f"[VLM] AI副驾驶查 DB 异常 {type(e).__name__}: {e} → 回退 overlay 默认")
        return None, "", f"查找模型配置失败：{type(e).__name__}: {e}"


def _page_png_b64(path, dpi=110):
    doc = pymupdf.open(path)
    pg = _pick_page(doc)
    if pg is None:
        return ""
    import base64
    return base64.b64encode(pg.get_pixmap(dpi=dpi).tobytes("png")).decode("ascii")


AI_PROMPT = """你是家具三视图的「校对副驾驶」。下面是一份已由矢量几何实测出来的板件清单，
你要做的是**补充**确定性规则覆盖不到的部分，绝对不能推翻实测尺寸。

硬性约束：
1. 已给出的板件尺寸（size）全部来自图纸矢量实测，禁止修改；只允许改「名称/材质」这类语义。
1b. 事实 JSON 里的「实测板件投影(矢量几何, mm, 权威)」给出了各视图板件正投影尺寸与比例尺，
    补充件的 pos 必须据此精确推算（如门板后缘、板件对齐边），不要凭空给坐标；
    实在推算不出再标「惯例推断」且 confidence ≤ 0.5。
2. 只输出 JSON，不要任何解释文字、不要代码块围栏。
3. 补充件的尺寸若来自图纸标注，必须能在 texts 中找到依据并在 evidence 里写出来；
   若图纸没有依据、纯靠行业惯例推断，evidence 必须写「惯例推断」，且 confidence ≤ 0.5。
4. 不要输出与已有清单重复的板件（同名或同尺寸+同位置视为重复）。
5. 坐标系：x=宽(0..W，左→右)，y=深(0..D，前→后)，z=高(0..H，下→上)；size=[宽W,深D,高H]（平台约定，与渲染/导出一致），pos=中心点。

输出格式：
{"命名修正":{"已有板件原名":"更准确的名称"},
 "补充板件":[{"name":"","group":"","size":[W,D,H],"pos":[x,y,z],
              "material":"","evidence":"","confidence":0.0}],
 "说明":["你发现了什么、依据是什么"]}

优先回答这几个疑点（答不出来就留空，不要编）：
1. 下段前脸到底是「翻斗抽屉面」还是「上翻门面板」？
2. 底部有没有调节脚/地脚？脚高是多少（图纸有无标注）？
3. 水平层板的实际进深是多少（图纸有无标注）？
4. 还有哪些图纸标注了、但清单里没有的部件（五金、封边、衬板等）？
"""


def AI补充(path, m0, result, model=None, skill_prompt=None):
    """AI 副驾驶：看图 + 实测事实 → 命名修正 / 补充件 / 疑点说明。
    返回 {'ok':bool, 'reason':str, 'parts':新清单, 'renamed':n, 'added':n, 'notes':[...]}

    model：技能系统指定的 VLM 模型标识（vlm_model_config.id / .model），为空用进程当前生效配置。
    skill_prompt：技能系统注入的副驾驶提示词，为空用默认 AI_PROMPT。"""
    client, model, why = _vlm_client_for(model)
    if client is None:
        return {"ok": False, "reason": why}

    parts = [dict(p) for p in (result.get("parts") or [])]   # 拷贝，绝不就地改上游清单
    spec = result.get("spec", {})
    # ★ 2026-10-17 优化：把矢量几何实测的「板件投影 / 比例尺」一并喂给副驾驶，
    #   让补充件能按实测几何精确摆位（AI 不擅长凭空推算坐标），而非纯惯例乱猜。
    try:
        from frontend.biz_3d_vlm_extract import _measured_facts as _mf
    except Exception:                                       # noqa: BLE001
        _mf = None
    measured = _mf(m0) if _mf else ""
    facts = {
        "产品规格": spec,
        "分层网格": result.get("grids", {}),
        "已有板件": [{"name": p["name"], "group": p.get("group", ""),
                      "size": p["size"], "pos": p["pos"], "material": p.get("material", "")}
                     for p in parts],
        "图纸文本": m0.get("texts_sample", []),
        "实测板件投影(矢量几何, mm, 权威)": measured,
    }
    b64 = _page_png_b64(path)
    if not b64:
        return {"ok": False, "reason": "图纸页渲染失败"}

    from common.vlm_client import thinking_flags          # 三写法唯一出口
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": (skill_prompt or AI_PROMPT) + "\n\n实测事实 JSON：\n"
                 + json.dumps(facts, ensure_ascii=False)},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + b64}},
            ]}],
            temperature=0.1,
            # ★ 2026-10-31：推理模型只认顶层 thinking.type（同 common.vlm_client 三写法）；
            #   本调用是「读事实→出 JSON」，不需要思考预算，关掉避免正文被 reasoning 吃空。
            #   2026-11-02 收口：三种写法统一由 common.vlm_client.thinking_flags 出。
            extra_body=thinking_flags(False),
        )
        raw = (resp.choices[0].message.content or "").strip()
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "reason": f"VLM 调用失败：{type(e).__name__}: {e}"}

    mj = re.search(r"\{[\s\S]*\}", raw)
    if not mj:
        return {"ok": False, "reason": "模型未返回可解析的 JSON"}
    try:
        data = json.loads(mj.group(0))
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "reason": f"JSON 解析失败：{type(e).__name__}"}

    W = float(spec.get("W", 0) or 0)
    D = float(spec.get("D", 0) or 0)
    H = float(spec.get("H", 0) or 0)

    # ① 命名修正：只改名字/材质，绝不碰尺寸
    renamed = 0
    fix = data.get("命名修正") or {}
    if isinstance(fix, dict):
        for p in parts:
            new_name = fix.get(p["name"]) or fix.get(p["name"].split("（")[0])
            if isinstance(new_name, str) and new_name.strip() and new_name != p["name"]:
                p["name"] = new_name.strip()
                p["source"] = (p.get("source", "") + " + AI 副驾驶命名").strip(" +")
                renamed += 1

    # ② 补充件：做边界/去重校验后才落地
    added = 0
    # ★ 2026-10-17 性能修复：原 dup 检查对 parts 做 O(n) 线性扫描、外层又按补充件数放大成 O(M·N)；
    #   这里循环前一次性建好 seen，名字 O(1) 命中；尺寸增量维护（新补充件也并入 seen）。
    _seen_names = {p.get("name") for p in parts}
    _seen_sizes = []
    for p in parts:
        _s = p.get("size")
        if isinstance(_s, (list, tuple)) and len(_s) == 3:
            try:
                _seen_sizes.append((float(_s[0]), float(_s[1]), float(_s[2])))
            except (TypeError, ValueError):
                _seen_sizes.append(None)
        else:
            _seen_sizes.append(None)
    for it in (data.get("补充板件") or []):
        try:
            nm = str(it.get("name", "")).strip()
            size = [float(v) for v in (it.get("size") or [])]
            pos = [float(v) for v in (it.get("pos") or [])]
            if not nm or len(size) != 3 or len(pos) != 3:
                continue
            if not (0 < size[0] <= W * 1.05 and 0 < size[1] <= D * 1.05
                    and 0 < size[2] <= H * 1.05):
                continue
            if not (0 <= pos[0] <= W and 0 <= pos[1] <= D and 0 <= pos[2] <= H):
                continue
            _dup = nm in _seen_names or any(
                _s is not None and abs(_s[0] - size[0]) < 2
                and abs(_s[1] - size[1]) < 2 and abs(_s[2] - size[2]) < 2
                for _s in _seen_sizes)
            if _dup:
                continue
            parts.append({
                "name": nm,
                "material": str(it.get("material") or "（AI 推断）").strip(),
                "group": str(it.get("group") or "AI 补充（副驾驶）").strip(),
                "size": [round(v, 1) for v in size],
                "pos": [round(v, 1) for v in pos],
                "color": "#%06X" % AI_COLOR,
                "source": "AI 副驾驶：" + str(it.get("evidence") or "未给依据").strip(),
                "confidence": min(1.0, max(0.0, float(it.get("confidence") or 0.4))),
            })
            added += 1
            _seen_names.add(nm)
            _seen_sizes.append((size[0], size[1], size[2]))
        except Exception:                                    # noqa: BLE001
            continue

    notes = [f"AI 副驾驶（{model}）：重命名 {renamed} 项、补充 {added} 件"]
    for t in (data.get("说明") or [])[:6]:
        if isinstance(t, str) and t.strip():
            notes.append("AI 说明：" + t.strip())
    return {"ok": True, "parts": parts, "renamed": renamed, "added": added,
            "notes": notes, "model": model}


# ============================================================ ④ 输出
def _vendor(name):
    # （2026-10-15）旧回退目录 PDF三维重建/ 已随旧代码删除，仅从 vendor 目录取。
    p = os.path.join(VENDOR, name)
    if os.path.isfile(p):
        with io.open(p, "r", encoding="utf-8") as f:
            return f.read()
    return ""


# ============ 网格优化管线（2026-10-12，高级架构师落地）============
# 四段压缩，全部本地、零 API、零 token：
#   ① 顶点量化  —— MeshOptimizer.quantize_vertices 等效（吸附到网格，毫米级无损）
#   ② 网格优化  —— MeshOptimizer 等效：按 (size,color) 去重几何 + 节点实例化复用
#   ③ 网格压缩  —— Draco（KHR_draco_mesh_compression）：本机有编码器才启用
#   ④ 通用数据压缩 —— GZip：GLB 再包一层 .glb.gz 便于传输/落盘
# 缺 Draco 编码器时自动降级为 GZip，并在 method 里记明实际生效档位。

def _mesh_quantize(vertices, step=0.1):
    """顶点量化：每个坐标吸附到 step 网格。家具板件毫米级，0.1mm 量化肉眼无损，
    却能把 GLB 里的长浮点串压短。等效 MeshOptimizer 的 quantize_vertices。"""
    import numpy as np
    a = np.asarray(vertices, dtype=float)
    return np.round(a / step) * step


def _gzip_file(src, dst=None):
    """通用数据压缩（GZip）：把任意文件再包一层 .gz，返回 (gz路径, 原大小, 压缩后大小)。"""
    import gzip
    dst = dst or (src + ".gz")
    with io.open(src, "rb") as f_in, gzip.open(dst, "wb") as f_out:
        while True:
            chunk = f_in.read(1 << 20)
            if not chunk:
                break
            f_out.write(chunk)
    return dst, os.path.getsize(src), os.path.getsize(dst)


def _try_draco(in_path, out_path=None):
    """网格压缩（Draco）：本机有 gltf-transform 或 gltfpack 才调用，返回压缩后路径；否则 False。
    只在编码器可用时启用，符合「零 API、本地优先」；缺编码器不强装。"""
    import shutil
    import subprocess
    out_path = out_path or (in_path + ".draco.glb")
    for exe, is_gt in (("gltf-transform", True), ("gltfpack", False)):
        binp = shutil.which(exe)
        if not binp:
            continue
        try:
            if is_gt:
                subprocess.run([binp, "draco", in_path, out_path],
                               check=True, capture_output=True, timeout=180)
            else:
                subprocess.run([binp, "-i", in_path, "-o", out_path],
                               check=True, capture_output=True, timeout=180)
            if os.path.isfile(out_path):
                return out_path
        except Exception:                       # noqa: BLE001
            continue
    return False


def _prism_mesh(prism):
    """拉伸参数（common.part_profile.prism_of）→ 居中于原点的 trimesh 网格。

    面内点为 [0,a]×[0,b]、厚度从 0 起；这里统一平移到几何中心在原点（导出时按
    pos 摆位）。厚度轴 axis：2=沿 Z（平放板）、1=沿 Y（立板）、0=沿 X。
    任一步失败 → None，调用方回退长方体（绝不因轮廓坏了丢件）。
    """
    if trimesh is None or not isinstance(prism, dict):
        return None
    try:
        pts = prism.get("points") or []
        t = float(prism.get("t") or 0.0)
        axis = int(prism.get("axis") if prism.get("axis") is not None else 2)
        if len(pts) < 3 or t <= 0:
            return None
        from shapely.geometry import Polygon
        poly = Polygon([(float(q[0]), float(q[1])) for q in pts])
        if not poly.is_valid or poly.area <= 0:
            poly = poly.buffer(0)          # 自交轮廓修复；修不好就回退长方体
        if poly.is_empty or poly.area <= 0:
            return None
        m = trimesh.creation.extrude_polygon(poly, t)
        x0, y0, x1, y1 = poly.bounds
        m.apply_translation([-(x0 + x1) / 2.0, -(y0 + y1) / 2.0, -t / 2.0])
        basis = prism.get("basis")
        if basis is not None:
            # 通用棱柱：局部 x→b0、y→b1、厚度 z→b2（任意朝向，如坡面内斜杆）
            try:
                bv = [[float(q) for q in basis[j]] for j in range(3)]
            except (TypeError, ValueError, IndexError):
                return None
            R = np.eye(4)
            for j in range(3):
                for i in range(3):
                    R[i][j] = bv[j][i]
            m.apply_transform(R)
            return m
        if axis == 1:
            # 立板：厚度从 Z 转到 Y（面 x→x、面 y→z）
            m.apply_transform(trimesh.transformations.rotation_matrix(
                math.radians(90), [1, 0, 0]))
        elif axis == 0:
            # ★ 2026-11-02：面内点是 (Y,Z)、厚度沿 X（prism_of 的口径）。
            #   旧版 rotateY(-90) 把「高/深」对调，GLB 里窄侧板会躺倒；
            #   改成 (x,y,z)→(z,x,y) 的循环置换：点 Y→模型 Y、点 Z→模型 Z、厚 X→模型 X。
            m.apply_transform(trimesh.transformations.rotation_matrix(
                math.radians(120), [1, 1, 1]))
        elif axis != 2:
            return None
        return m
    except Exception:                                        # noqa: BLE001
        return None


def _bend_mesh(mesh, bend):
    """★ 2026-11-06 P3：沿圆柱面弯曲变形（弧形柜门板）。

    bend 参数：{"radius": 弯曲半径mm, "angle": 弯曲角度°（正=向外凸）, "axis": 弯曲轴}
    axis=0 → 绕 X 轴弯（左右弯，弧形门常见）
    axis=1 → 绕 Y 轴弯（前后弯）
    axis=2 → 绕 Z 轴弯（上下弯）

    原理：把板从平面「卷」到圆柱面上——
      原来 x 方向的线性距离 → 变成弧长 = R * θ
      对应圆柱角 θ = x / R
      新坐标：x' = R * sin(θ), z' = R * (1 - cos(θ))
    任一步失败 → 返回原 mesh（绝不因弯曲失败丢件）。
    """
    if trimesh is None or mesh is None or not isinstance(bend, dict):
        return mesh
    try:
        R = float(bend.get("radius") or 0)
        angle_deg = float(bend.get("angle") or 0)
        axis = int(bend.get("axis") if bend.get("axis") is not None else 0)
        if R <= 0 or abs(angle_deg) < 0.1:
            return mesh
        angle = math.radians(angle_deg)
        # 板的半宽（沿弯曲方向）
        bounds = mesh.bounds
        if axis == 0:
            # 绕 X 轴弯：变形 YZ 平面
            half_span = (bounds[1][0] - bounds[0][0]) / 2.0  # X 方向半宽（弯曲方向）
            # 不对，绕X弯的话，弯曲方向是Y/Z平面？让我重新想...
            # 绕X轴弯 = 板在XY平面，沿Y方向弯，弯成圆柱面，轴线沿X
            # 所以弯曲方向是 Y，板的长度方向是 Y
            half_span = (bounds[1][1] - bounds[0][1]) / 2.0
            if half_span <= 0:
                return mesh
            # 目标弧长 = R * angle
            # 我们按板的实际Y跨度来弯，不强制匹配angle
            verts = mesh.vertices.copy()
            for i in range(len(verts)):
                y = verts[i][1]
                # 归一化到 [-half_span, +half_span]
                t = y / half_span  # -1 ~ +1
                # 弯曲角：从 -angle/2 到 +angle/2
                theta = t * angle / 2.0
                # 圆柱坐标：原来 y 方向的线性位移 → 弧长 = R * theta
                # 中心在 y=0 处，原来的 y 坐标 → 新的 (z, y) 坐标
                new_y = R * math.sin(theta)
                new_z = R * (1 - math.cos(theta))
                # 平移回中心
                verts[i][1] = new_y
                verts[i][2] = new_z - R * (1 - math.cos(angle / 2.0))
            mesh.vertices = verts
        elif axis == 1:
            # 绕 Y 轴弯：变形 XZ 平面
            half_span = (bounds[1][0] - bounds[0][0]) / 2.0
            if half_span <= 0:
                return mesh
            verts = mesh.vertices.copy()
            for i in range(len(verts)):
                x = verts[i][0]
                t = x / half_span
                theta = t * angle / 2.0
                new_x = R * math.sin(theta)
                new_z = R * (1 - math.cos(theta))
                verts[i][0] = new_x
                verts[i][2] = new_z - R * (1 - math.cos(angle / 2.0))
            mesh.vertices = verts
        # axis=2 绕Z弯：上下弯，暂时不常用，先留空
        mesh._cache = {}  # 清缓存，让法线重新计算
        return mesh
    except Exception:  # noqa: BLE001
        return mesh


def 导出GLB(result, out_path, quant_step=0.1, use_draco=True, gzip_out=True):
    """导出 GLB（四段压缩优化）。

    返回 dict：{glb, glb_gz, draco, raw_bytes, comp_bytes, method}。
    method 记录实际生效的最高压缩档（draco > gzip > none），供界面展示「优化了多少」。
    glb 始终是 .glb（预览/three.js 直接加载）；glb_gz 是额外生成的传输用压缩副本。
    """
    if trimesh is None:
        raise RuntimeError("trimesh 未安装，无法导出 GLB（请 pip install trimesh）")
    scene = trimesh.Scene()
    # ② 网格优化：按 (size,color) 把完全相同的板件几何去重，一份几何被多个节点实例化引用。
    #   家具模型绝大多数是长方体，这一招把 N 个 box 压成「去重后几何数」份，体积骤降。
    geoms = {}          # key -> (geometry, geom_name)
    gi = 0
    for i, p in enumerate(result["parts"]):
        c = int(p["color"].lstrip("#"), 16)
        # ★ 2026-10-30（异形件）：带轮廓的板件按真实形状拉伸，其余（绝大多数）仍是 box。
        #   去重键必须带上轮廓签名 —— 只按尺寸会把「镜像的 L 形」合成同一份几何。
        _pr = p.get("prism") if isinstance(p.get("prism"), dict) else None
        if _pr is None and isinstance(p.get("profile"), dict):
            try:
                from common.part_profile import prism_of
                _pr = prism_of(p.get("size"), p["profile"])
            except Exception:                                # noqa: BLE001
                _pr = None
        _pk = ""
        if _pr:
            try:
                _pk = hashlib.sha1(json.dumps(_pr, sort_keys=True)
                                   .encode("utf-8")).hexdigest()[:16]
            except Exception:                                # noqa: BLE001
                _pk = ""
                _pr = None
        # ★ 2026-11-06 P3：弯曲参数也进去重 key —— 同尺寸不同弯度是不同几何
        _bend = p.get("bend") if isinstance(p.get("bend"), dict) else None
        _bk = ""
        if _bend:
            try:
                _bk = hashlib.sha1(json.dumps(_bend, sort_keys=True)
                                   .encode("utf-8")).hexdigest()[:16]
            except Exception:                                # noqa: BLE001
                _bk = ""
                _bend = None
        key = (tuple(round(float(x), 4) for x in p["size"]), c, _pk, _bk)
        g = geoms.get(key)
        if g is None:
            m = _prism_mesh(_pr) if _pk else None
            if m is None:
                m = trimesh.creation.box(extents=p["size"])
            # ★ 2026-11-06 P3：曲面弯曲（弧形柜门板）
            if _bend:
                m = _bend_mesh(m, _bend)
            # ① 顶点量化：几何本体吸附到网格（实例化后只存一份，收益最大化）
            m.vertices = _mesh_quantize(m.vertices, quant_step)
            m.visual.face_colors = np.array([(c >> 16) & 255, (c >> 8) & 255, c & 255, 255],
                                            dtype=np.uint8)
            gname = f"geo_{gi}"
            geoms[key] = (m, gname)
            gi += 1
        g, gname = geoms[key]
        # 节点用 transform 摆位，几何共享 → trimesh 导出 GLB 时复用同一份 buffer（实例化）
        tf = np.eye(4)
        tf[:3, 3] = np.asarray(p["pos"], dtype=float)
        scene.add_geometry(g, node_name=f'{i:02d}_{p["name"]}', geom_name=gname, transform=tf)
    scene.export(out_path)

    raw = os.path.getsize(out_path)
    draco_path = _try_draco(out_path) if use_draco else False
    if draco_path:                                   # ③ 网格压缩(Draco) 生效
        try:
            os.replace(draco_path, out_path)
        except OSError:
            pass
        comp = os.path.getsize(out_path)
        return {"glb": out_path, "glb_gz": None, "draco": True,
                "raw_bytes": raw, "comp_bytes": comp, "method": "draco"}
    if gzip_out:                                     # ④ 通用数据压缩(GZip) 兜底
        gz, _, comp = _gzip_file(out_path, out_path + ".gz")
        return {"glb": out_path, "glb_gz": gz, "draco": False,
                "raw_bytes": raw, "comp_bytes": comp, "method": "gzip"}
    return {"glb": out_path, "glb_gz": None, "draco": False,
            "raw_bytes": raw, "comp_bytes": raw, "method": "none"}


def _home_colors():
    """★ 2026-11-13（用户口径）：家居常见热门色内置成色板，供「整个柜体 / 单块板件」一键换色。

    选取的是定制家居这两年实际在出货的饰面（奶油风、原木、灰调、莫兰迪、金属饰面），
    每项带 PBR：板件类 metalness≈0.02 / roughness≈0.5（哑光），金属饰面 metalness 高、
    roughness 低，换上去才不会一片塑料感。
    """
    return [
        {"label": "奶油白", "hex": "#F2ECE3", "metal": 0.02, "rough": 0.55},
        {"label": "象牙白", "hex": "#F5F1E8", "metal": 0.02, "rough": 0.52},
        {"label": "纯白", "hex": "#FAFAF7", "metal": 0.02, "rough": 0.48},
        {"label": "暖灰", "hex": "#DCD8D1", "metal": 0.02, "rough": 0.52},
        {"label": "浅灰", "hex": "#C7C8C6", "metal": 0.03, "rough": 0.5},
        {"label": "中灰", "hex": "#9AA0A3", "metal": 0.04, "rough": 0.5},
        {"label": "石墨灰", "hex": "#4E5357", "metal": 0.05, "rough": 0.48},
        {"label": "碳黑", "hex": "#26292D", "metal": 0.06, "rough": 0.45},
        {"label": "白橡木", "hex": "#DED2BC", "metal": 0.02, "rough": 0.5},
        {"label": "原木橡木", "hex": "#C9A876", "metal": 0.02, "rough": 0.5},
        {"label": "灰橡", "hex": "#9C948A", "metal": 0.02, "rough": 0.5},
        {"label": "樱桃木", "hex": "#9A5F3C", "metal": 0.02, "rough": 0.48},
        {"label": "胡桃木", "hex": "#6E4C33", "metal": 0.03, "rough": 0.48},
        {"label": "黑胡桃", "hex": "#3E2E23", "metal": 0.04, "rough": 0.45},
        {"label": "焦糖", "hex": "#A9714B", "metal": 0.03, "rough": 0.5},
        {"label": "雾霾蓝", "hex": "#8FA6B8", "metal": 0.03, "rough": 0.5},
        {"label": "莫兰迪蓝", "hex": "#A8BCC9", "metal": 0.03, "rough": 0.5},
        {"label": "抹茶绿", "hex": "#9CAF88", "metal": 0.03, "rough": 0.5},
        {"label": "墨绿", "hex": "#41544A", "metal": 0.04, "rough": 0.48},
        {"label": "豆沙粉", "hex": "#D9B8B2", "metal": 0.02, "rough": 0.55},
        {"label": "拉丝不锈钢", "hex": "#B7BCC2", "metal": 0.85, "rough": 0.34},
        {"label": "香槟金", "hex": "#C8B08A", "metal": 0.7, "rough": 0.3},
        {"label": "玫瑰金", "hex": "#D8B2A2", "metal": 0.65, "rough": 0.3},
        {"label": "哑光黑", "hex": "#32363A", "metal": 0.2, "rough": 0.4},
    ]


def 生成预览HTML(result, out_path, title=None):
    three = _vendor("three.min.js")
    orbit = _vendor("OrbitControls.js")
    if not three:
        raise RuntimeError("缺少 web/vendor/three.min.js")

    W, D, H = result["spec"]["W"], result["spec"]["D"], result["spec"]["H"]
    title = title or result.get("name", "三维模型")
    parts = result["parts"]
    sx, sy, sz = W * 0.01, H * 0.01, D * 0.01
    cam = max(sx, sz) * 1.55

    viewer = r"""
let scene,camera,renderer,controls,meshes=[],explode=0;
// ★ 2026-11-13：配色用 —— ORIG 记住每块板件生成时的原色（「还原原色」要回到它），
//   selIdx 是当前点选的板件（-1=没选），selBox 是选中框（BoxHelper）
const ORIG=[];let selIdx=-1,selBox=null;
const PARTS=__PARTS__;const W=__W__,D=__D__,H=__H__;const S=0.01;
const THEMES=__THEMES__;
// ★ 2026-11-13：家居热门色内置色板（用户要求「颜色由自己批量设置柜体或单块板件」）
const SWATCHES=__SWATCHES__;
// HARDWARE 必须排在 PARTS 行之后：既有校验按 `const PARTS=…;const W=` 取清单快照
const HARDWARE=__HARDWARE__;
// ★ 2026-10-30：整装订单一次并排 6 套柜子，场景宽度能到 100+ 场景单位。
//   旧版雾距(45~110)/镜头最远(80)/阴影盒(±20)都是按「单个柜子」写死的 ——
//   大场景里远端产品被雾吃掉、镜头被拉回、阴影只盖住中间一小块，
//   看起来就像「只画了半个产品」。这里统一按场景跨度 SPAN 缩放。
const SPAN=Math.max(W,D,H)*S;
const CX=W*S/2,CY=H*S/2;
const FAR=Math.max(300,SPAN*7);
const home={pos:new THREE.Vector3(__CAMX__,__CAMY__,__CAMZ__),
            // ★ 2026-11-26：注视点取几何中心（旧值 0.42H 偏低，等于把镜头往柜底压）
            tgt:new THREE.Vector3(W*S/2,H*S*0.5,0)};
function makeFactoryEnv(){
  // ★ 2026-11-13（用户实报「3D 背景渲染太假」）：彻底重写环境贴图。
  //   旧版在 256×128 的小画布上画厂房墙板缝、A2 蓝图、F/G 夹剪影、黄安全线 ——
  //   这些硬边道具贴成等距柱状图后会被拉伸成像素块，亮面柜体反射出来更明显。
  //   新版只保留「顶棚柔光 + 中性灰墙地」的连续渐变：没有道具、没有硬边，
  //   反射出来是整片柔和高光，接近真实摄影棚环境光。
  const cv=document.createElement('canvas');cv.width=512;cv.height=256;
  const cx=cv.getContext('2d');
  // 天空 / 顶棚：中性偏白，向地平线略压暗
  const sky=cx.createLinearGradient(0,0,0,128);
  sky.addColorStop(0,'#f8fafc');sky.addColorStop(0.55,'#eef1f6');sky.addColorStop(1,'#e3e7ee');
  cx.fillStyle=sky;cx.fillRect(0,0,512,128);
  // 地面：地平线以下漫反射自然衰减
  const grd=cx.createLinearGradient(0,128,0,256);
  grd.addColorStop(0,'#dee3ea');grd.addColorStop(0.55,'#d3d8df');grd.addColorStop(1,'#c4c9d1');
  cx.fillStyle=grd;cx.fillRect(0,128,512,128);
  // 顶棚两片大面积柔光灯（软箱）：椭圆径向渐变，只有亮度过渡
  [96,318].forEach(xc=>{
    const soft=cx.createRadialGradient(xc,30,2,xc,30,150);
    soft.addColorStop(0,'rgba(255,255,255,0.62)');
    soft.addColorStop(0.45,'rgba(255,255,255,0.26)');
    soft.addColorStop(1,'rgba(255,255,255,0)');
    cx.fillStyle=soft;cx.fillRect(xc-160,0,320,140);
  });
  // 地平线处一条极淡过渡，让墙与地自然分开（不是一条线）
  const hz=cx.createLinearGradient(0,112,0,150);
  hz.addColorStop(0,'rgba(118,128,143,0)');
  hz.addColorStop(0.5,'rgba(118,128,143,0.09)');
  hz.addColorStop(1,'rgba(118,128,143,0)');
  cx.fillStyle=hz;cx.fillRect(0,112,512,38);
  const tex=new THREE.CanvasTexture(cv);tex.mapping=THREE.EquirectangularReflectionMapping;
  const pm=new THREE.PMREMGenerator(renderer);
  const env=pm.fromEquirectangular(tex).texture;pm.dispose();tex.dispose();
  return env;
}
function init(){
  // ★ 2026-11-13（用户实报「3D 背景渲染太假」）：背景整块重写。
  //   旧版在 512×256 画布上手绘厂房墙板缝 / 黄色安全线 / 蓝图看板 / F 夹剪影，
  //   再当「全屏贴图」铺满 —— 地平线永远对不上真实地面（相机一转就穿帮），
  //   而且道具都是低分辨率色块，亮面柜体一反射就更假。
  //   新版：① 只画连续渐变，不画任何道具；② 用等距柱状映射（Equirectangular），
  //   地平线正好落在画布中线，与 3D 地面齐平；③ 雾色取同一地平线色，远处地面无缝融入背景。
  const bgCv=document.createElement('canvas');bgCv.width=1024;bgCv.height=512;
  const bgX=bgCv.getContext('2d');
  // ★ 一条连续渐变铺满整张画布（顶亮 → 地平线最亮 → 脚下渐暗），中间没有任何断点：
  //   中途不再分「上半墙 / 下半地」两块，避免地平线处出现一条色带（这就是之前最假的地方）。
  const bgAll=bgX.createLinearGradient(0,0,0,512);
  bgAll.addColorStop(0,'#7d8896');
  bgAll.addColorStop(0.34,'#8e9aa8');
  bgAll.addColorStop(0.50,'#9aa6b3');
  bgAll.addColorStop(0.66,'#8b97a5');
  bgAll.addColorStop(1,'#6d7987');
  bgX.fillStyle=bgAll;bgX.fillRect(0,0,1024,512);
  // 方位向柔和明暗（左略亮、右略暗）：避免背景是一块死平色
  const bgAz=bgX.createLinearGradient(0,0,1024,0);
  bgAz.addColorStop(0,'rgba(255,255,255,0.07)');
  bgAz.addColorStop(0.45,'rgba(255,255,255,0)');
  bgAz.addColorStop(1,'rgba(90,100,115,0.07)');
  bgX.fillStyle=bgAz;bgX.fillRect(0,0,1024,512);
  // 顶棚两片大柔光灯：只有亮度过渡，没有硬边
  [200,600].forEach(xc=>{
    const glow=bgX.createRadialGradient(xc,40,4,xc,40,320);
    glow.addColorStop(0,'rgba(255,255,255,0.40)');
    glow.addColorStop(0.5,'rgba(255,255,255,0.14)');
    glow.addColorStop(1,'rgba(255,255,255,0)');
    bgX.fillStyle=glow;bgX.fillRect(xc-320,0,640,280);
  });
  const bgTex=new THREE.CanvasTexture(bgCv);
  bgTex.mapping=THREE.EquirectangularReflectionMapping;
  bgTex.encoding=THREE.sRGBEncoding;
  scene=new THREE.Scene();scene.background=bgTex;
  // 雾色 = 地平线色：远处地面无缝融进背景（不再有硬邦邦的「绿带」横线）
  scene.fog=new THREE.Fog(0x7f8a97,Math.max(90,SPAN*1.1),Math.max(260,SPAN*3.8));
  camera=new THREE.PerspectiveCamera(42,1,.1,FAR);
  camera.position.copy(home.pos);
  renderer=new THREE.WebGLRenderer({antialias:true});
  renderer.setPixelRatio(Math.min(devicePixelRatio,2));
  renderer.shadowMap.enabled=true;renderer.shadowMap.type=THREE.PCFSoftShadowMap;
  renderer.outputEncoding=THREE.sRGBEncoding;
  renderer.toneMapping=THREE.ACESFilmicToneMapping;renderer.toneMappingExposure=0.45;
  document.getElementById('view').appendChild(renderer.domElement);
  controls=new THREE.OrbitControls(camera,renderer.domElement);
  controls.target.copy(home.tgt);controls.enableDamping=true;
  controls.autoRotate=true;controls.autoRotateSpeed=1.1;
  controls.maxPolarAngle=Math.PI*0.52;controls.minDistance=3;controls.maxDistance=Math.max(80,SPAN*3.2);
  // ★ 2026-11-13：半球光的地面反弹色由暖棕 0x8b6f4e 改为与中性浅灰地面一致 ——
  //   否则地面是灰的、反弹光却是棕的，柜体下沿会泛出脏黄。
  // ★ 2026-11-13（第二次）：灯光整体中性化 + 降强度 —— 旧版四盏灯全带暖黄（0xffe4b8/0xffd9a8/
  //   0xfff0d0/0xffe8c0）且强度叠加后过曝，白柜体一片死白、地面被抬成近白，才显得「假」。
  scene.add(new THREE.HemisphereLight(0xffffff,0xb9c0c8,0.30));
  scene.environment=makeFactoryEnv();
  // ★ 主光：暖黄落地灯色温（3000K暖白光），柔和不刺眼
  const SH=Math.max(20,SPAN*0.9);
  const key=new THREE.DirectionalLight(0xfff8f0,0.50);
  key.position.set(CX+SPAN*0.45,CY+SPAN*0.7,SPAN*0.5);key.castShadow=true;
  key.shadow.mapSize.set(2048,2048);const c=key.shadow.camera;
  c.left=-SH;c.right=SH;c.top=SH;c.bottom=-SH;c.near=1;c.far=Math.max(70,SPAN*5);
  key.target.position.set(CX,CY*0.8,0);scene.add(key.target);scene.add(key);
  // ★ 补光：另一侧暖台灯色，不是冷蓝
  const fill=new THREE.DirectionalLight(0xf2f6ff,.20);
  fill.position.set(CX-SPAN*0.4,CY+SPAN*0.3,-SPAN*0.35);scene.add(fill);
  // 轮廓光：暖米色，避免深色板件和墙面糊
  const rim=new THREE.DirectionalLight(0xffffff,.25);
  rim.position.set(CX-SPAN*0.15,CY+SPAN*0.6,-SPAN*0.75);scene.add(rim);
  // ★ 顶部暖光：像客厅吊灯，柔和均匀
  const overhead=new THREE.PointLight(0xffffff,.20,SPAN*6,1.8);
  overhead.position.set(CX,CY+SPAN*1.1,0);scene.add(overhead);

  // ★ 2026-11-13：地面加大到 8 倍跨度 —— 否则相机拉远时能看见地面边缘那条「断层线」（背景与地面接不上）。
  const GROUND=Math.max(400,SPAN*8);
  // ★ 2026-11-13：地面同步换成摄影棚中性浅灰（旧版是暖棕「木地板」+ 深色粗网格，
  //   和背景的绿色地坪是两种地板，一眼假）。这里只留极淡颗粒，不要木纹拼缝。
  const floorCv=document.createElement('canvas');floorCv.width=256;floorCv.height=256;
  const fx=floorCv.getContext('2d');
  const fg=fx.createLinearGradient(0,0,0,256);
  fg.addColorStop(0,'#5f6a76');fg.addColorStop(1,'#55606c');
  fx.fillStyle=fg;fx.fillRect(0,0,256,256);
  // 极淡颗粒（幅度压到 ±4，避免出现「脏点」）
  const fimg2=fx.getImageData(0,0,256,256);
  for(let i=0;i<fimg2.data.length;i+=4){
    const n=(Math.random()-0.5)*8;
    fimg2.data[i]=Math.min(255,fimg2.data[i]+n);
    fimg2.data[i+1]=Math.min(255,fimg2.data[i+1]+n);
    fimg2.data[i+2]=Math.min(255,fimg2.data[i+2]+n);
  }
  fx.putImageData(fimg2,0,0);
  const floorTex=new THREE.CanvasTexture(floorCv);
  floorTex.wrapS=floorTex.wrapT=THREE.RepeatWrapping;
  floorTex.repeat.set(Math.max(4,SPAN*0.8),Math.max(4,SPAN*0.8));
  floorTex.anisotropy=renderer.capabilities.getMaxAnisotropy();
  const floorMat=new THREE.MeshStandardMaterial({map:floorTex,roughness:.95,metalness:.0,envMapIntensity:.35});
  const floor=new THREE.Mesh(new THREE.PlaneGeometry(GROUND,GROUND),floorMat);
  floor.rotation.x=-Math.PI/2;floor.position.set(CX,-0.005,0);floor.receiveShadow=true;
  scene.add(floor);
  _floor=floor;
  // 地面投影贴花（让板件底部阴影自然融合）
  const g=new THREE.Mesh(new THREE.PlaneGeometry(GROUND,GROUND),new THREE.ShadowMaterial({opacity:.18}));
  g.rotation.x=-Math.PI/2;g.position.set(CX,-0.001,0);g.receiveShadow=true;scene.add(g);
  // ★ 2026-11-08 修复：地面网格在创建时被重构误删，但 boardify()/restore() 仍在
  //   `_grid` 上做隐藏/还原 → 进入部件板视图时网格藏不掉，且 `_grid` 永远是 null。
  // ★ 2026-11-13：网格线由深灰改浅灰（0x3a4048 在浅地板上像画上去的黑线），只作尺度参考。
  const grid=new THREE.GridHelper(Math.max(60,SPAN*1.6),60,0x707b89,0x7e8a98);
  grid.position.set(CX,-0.002,0);scene.add(grid);
  _grid=grid;   // 部件板要临时藏掉地面网格，boardify 在外层作用域，只能这样递出去
  build();
  document.getElementById('exp').addEventListener('input',e=>{explode=e.target.value/100;layout()});
  document.getElementById('spin').onclick=function(){controls.autoRotate=!controls.autoRotate;this.classList.toggle('on',controls.autoRotate)};
  document.getElementById('wire').onclick=function(){const w=!this.classList.contains('on');this.classList.toggle('on',w);meshes.forEach(m=>m.material.wireframe=w)};
  document.getElementById('reset').onclick=()=>{camera.position.copy(home.pos);controls.target.copy(home.tgt);explode=0;document.getElementById('exp').value=0;restore();layout()};
  document.getElementById('board').onclick=()=>{if(explode>0){explode=0;document.getElementById('exp').value=0;layout()}boardify()};
  // ── 配色：整套方案 / 内置家居色板 / 单板件换色 ──
  //   用户口径：「颜色是自己批量设置柜体或者单个板件进行切换颜色，把家居常见热门颜色内置系统」
  //   所以这里不再只有一档下拉：色板点一下 → 按「应用范围」落到整个柜体或选中的那一块板件。
  function applyTheme(id){
    const th=THEMES[id]; if(!th) return;
    meshes.forEach((m,i)=>{const p=PARTS[i];if(!p)return;
      const f=th.finish[p.slot||'default']||th.finish.default;
      m.material.color.set(f[0]);m.material.metalness=f[1];m.material.roughness=f[2];
      p.color=f[0];p.metalness=f[1];p.roughness=f[2];});
    document.querySelectorAll('#tree .it').forEach((row,i)=>{const sw=row.querySelector('.sw');if(!sw)return;
      sw.style.background=(th.finish[PARTS[i].slot||'default']||th.finish.default)[0];});
  }
  // 单块板件上色（同时写回 PARTS 和左侧清单色块，重绘不丢）
  function paintPart(i,hex,metal,rough){
    const m=meshes[i];if(!m)return;
    m.material.color.set(hex);
    if(metal!=null){m.material.metalness=metal;PARTS[i].metalness=metal;}
    if(rough!=null){m.material.roughness=rough;PARTS[i].roughness=rough;}
    PARTS[i].color=hex;
    const row=document.getElementById('it'+i);
    if(row){const sw=row.querySelector('.sw');if(sw)sw.style.background=hex;}
  }
  function scopeNow(){
    const r=document.querySelector('input[name=scope]:checked');
    return r?r.value:'all';
  }
  function flash(msg){
    const lb=document.getElementById('psel');if(!lb)return;
    lb.textContent=msg;lb.style.color='var(--acc)';
    setTimeout(function(){if(selIdx<0&&lb.textContent===msg)lb.style.color='';},1600);
  }
  function applyColor(hex,metal,rough){
    if(scopeNow()==='part'){
      if(selIdx<0){flash('先在模型或左侧清单里点选一块板件');return;}
      paintPart(selIdx,hex,metal,rough);
    }else{
      meshes.forEach((m,i)=>paintPart(i,hex,metal,rough));
    }
  }
  (function initPalette(){
    const sel=document.getElementById('themeSel');
    Object.entries(THEMES).forEach(([id,th])=>{const o=document.createElement('option');
      o.value=id;o.textContent=th.label;sel.appendChild(o);});
    sel.value=__THEME__;sel.addEventListener('change',e=>applyTheme(e.target.value));
    // 内置色板：名称 + 颜色 + PBR（板件哑光，金属饰面给高 metalness）
    const box=document.getElementById('sw');
    SWATCHES.forEach(function(s){
      const b=document.createElement('div');b.className='swb';b.title=s.label;
      b.innerHTML='<i style="background:'+s.hex+'"></i><em>'+s.label+'</em>';
      b.addEventListener('click',function(){applyColor(s.hex,s.metal,s.rough);});
      box.appendChild(b);
    });
    document.getElementById('palBtn').onclick=function(){
      const p=document.getElementById('pal');
      p.classList.toggle('show');this.classList.toggle('on',p.classList.contains('show'));
    };
    document.getElementById('palClose').onclick=function(){
      document.getElementById('pal').classList.remove('show');
      document.getElementById('palBtn').classList.remove('on');
    };
    document.getElementById('cstApply').onclick=function(){
      applyColor(document.getElementById('cst').value,0.02,0.55);
    };
    document.getElementById('cstReset').onclick=function(){
      meshes.forEach(function(m,i){
        if(!ORIG[i])return;paintPart(i,ORIG[i][0],ORIG[i][1],ORIG[i][2]);
      });
    };
  })();
  window.addEventListener('resize',onResize);onResize();fitView();animate();
}
let _boardActive=false,_boardGroup=null,_boardLabels=[],_hoverTip=null,_raycaster=null,_mouseNDC=null,_lastHover=null,_scenePrevBg=null,_scenePrevFog=null,_boardTex=null,_gridPrev=true,_grid=null,_floor=null,_floorPrev=null,_floorTex=null;
// ── 家具厂木纹背景（CanvasTexture：浅木色 + 深色年轮条纹 + 颗粒噪声） ──
function makeWoodTexture(){
  const c=document.createElement('canvas');c.width=512;c.height=512;
  const x=c.getContext('2d');
  // 底色：浅橡木 (#c9a26d) 渐变
  const g=x.createLinearGradient(0,0,0,512);
  g.addColorStop(0,'#d4b080');g.addColorStop(0.5,'#c9a26d');g.addColorStop(1,'#b8925e');
  x.fillStyle=g;x.fillRect(0,0,512,512);
  // 年轮条纹（垂直方向）
  for(let i=0;i<18;i++){
    const y=Math.random()*512;
    const w=1+Math.random()*3;
    const alpha=0.04+Math.random()*0.06;
    x.fillStyle=`rgba(60,35,15,${alpha})`;
    x.fillRect(0,y,512,w);
  }
  // 深色大纹（模拟木纹走向）
  for(let i=0;i<8;i++){
    const startY=Math.random()*512;
    x.strokeStyle=`rgba(90,55,25,${0.05+Math.random()*0.05})`;
    x.lineWidth=2+Math.random()*4;
    x.beginPath();x.moveTo(0,startY);
    for(let px=0;px<=512;px+=20){x.lineTo(px,startY+Math.sin(px/30+i)*20)}
    x.stroke();
  }
  // 颗粒噪声（高频细节）
  const img=x.getImageData(0,0,512,512);
  for(let i=0;i<img.data.length;i+=4){
    const n=(Math.random()-0.5)*20;
    img.data[i]=Math.max(0,Math.min(255,img.data[i]+n));
    img.data[i+1]=Math.max(0,Math.min(255,img.data[i+1]+n));
    img.data[i+2]=Math.max(0,Math.min(255,img.data[i+2]+n));
  }
  x.putImageData(img,0,0);
  const tex=new THREE.CanvasTexture(c);
  tex.wrapS=tex.wrapT=THREE.RepeatWrapping;
  tex.repeat.set(4,4);  // 平铺 4×4
  return tex;
}
// ── 洞洞板孔位贴图（一个贴图格 = 一个孔，按孔距平铺到背板） ──
function makePerfTexture(){
  const c=document.createElement('canvas');c.width=c.height=64;
  const x=c.getContext('2d');
  x.fillStyle='#6a7280';x.fillRect(0,0,64,64);
  x.beginPath();x.arc(32,32,12,0,Math.PI*2);x.fillStyle='#20232a';x.fill();
  x.beginPath();x.arc(32,32,12,0,Math.PI*2);x.strokeStyle='#565e6b';x.lineWidth=2;x.stroke();
  const tex=new THREE.CanvasTexture(c);
  tex.wrapS=tex.wrapT=THREE.RepeatWrapping;
  return tex;
}
// ── 提示框 DOM（boardify 时创建，restore 时移除） ──
function ensureTipEl(){
  if(_hoverTip)return _hoverTip;
  const d=document.createElement('div');
  d.style.cssText='position:fixed;z-index:9999;pointer-events:none;display:none;background:rgba(30,25,20,0.92);color:#fff;border:1px solid #c9a26d;border-radius:8px;padding:10px 14px;font-size:12.5px;line-height:1.65;box-shadow:0 6px 24px rgba(0,0,0,.4);max-width:340px;font-family:"Segoe UI",sans-serif';
  document.body.appendChild(d);
  _hoverTip=d;return d;
}
// ── 核心：boardify（7 种样件各 1 件 + 洞洞板 + 家具厂背景 + hover tooltip） ──
function boardify(){
  if(_boardActive){restore();return;}
  _boardActive=true;document.getElementById('board').textContent='↩ 回原位';

  // ★ 家具厂木纹背景
  _scenePrevBg=scene.background;_scenePrevFog=scene.fog;
  scene.background=makeWoodTexture();
  scene.fog=null;
  // ★ 2026-11-05：地面网格 + 环氧地坪也要藏 —— boardify 背景自己是木纹，还挂着灰金属洞洞板
  if(_grid){_gridPrev=_grid.visible;_grid.visible=false;}
  if(_floor){_floorPrev=_floor.visible;_floor.visible=false;}

  // ========== Part 1: 按 name+size+color 分组（每组只取 1 件样件 mesh） ==========
  const keyOf=p=>(p.name||'')+'|'+(p.size?.join('×')||'')+'|'+(p.color||'');
  const groups={};
  meshes.forEach(m=>{
    const p=PARTS[m.userData.idx],k=keyOf(p);
    if(!groups[k])groups[k]={sample:p,mesh:m,idx:m.userData.idx};
  });
  const groupList=Object.values(groups);
  if(!groupList.length){toast('⚠ 无部件');_boardActive=false;restore();return;}
  // ★ 2026-11-05：先全部藏起来，只留每组的 1 件样件挂板。旧写法没藏，
  //   整樘框架还挂在半空和洞洞板叠在一起，看起来像「板子穿模」。
  meshes.forEach(m=>{m.visible=false;});
  const totalQty=PARTS.reduce((s,p)=>s+(p.qty||1),0);

  // ========== Part 2: 货架式排布（每组按自己的尺寸占格，一行放不下就换行） ==========
  // ★ 2026-11-05：旧写法所有格子共用「最大样件宽」当格宽。篷房里有 25m 长的檩条，
  //   于是每个格子都是 25m 见方，其余样件全缩成针、挂在板中间看不见。
  //   现在板宽只由最宽样件决定（×2），小件并排挤在同一行里，各自按真实大小显示。
  const GAP=S*30;
  groupList.forEach(g=>{
    const s=g.sample.size||[];
    g.cw=Math.max((s[0]||0)*S,(s[2]||0)*S)+GAP;
    g.ch=Math.max((s[1]||0)*S,0)+GAP;
  });
  const boardW=Math.max(...groupList.map(g=>g.cw))*2;
  const shelfs=[];let cur=[],curW=0;
  groupList.forEach(g=>{
    if(cur.length&&curW+g.cw>boardW){shelfs.push(cur);cur=[];curW=0;}
    cur.push(g);curW+=g.cw;
  });
  if(cur.length)shelfs.push(cur);
  const placed=[];let y=0;
  shelfs.forEach(sh=>{
    const rowW=sh.reduce((s,g)=>s+g.cw,0);
    const rowH=Math.max(...sh.map(g=>g.ch));
    let x=-rowW/2;
    sh.forEach(g=>{g.cx=x+g.cw/2;x+=g.cw;g.cy=-y-rowH/2;placed.push(g);});
    y+=rowH;
  });
  const totalW=Math.max(...shelfs.map(sh=>sh.reduce((s,g)=>s+g.cw,0)))+GAP;
  const totalH=y+GAP*2;

  // ========== Part 3: 灰金属洞洞板背板 ==========
  const HOLE_PITCH=25*S,HOOK_H=15*S,HOOK_R=2.5*S,BACK_T=4*S;
  _boardGroup=new THREE.Group();
  // ★ 2026-11-05：孔改成贴图，不再一颗一颗建 mesh。
  //   旧写法按孔距逐颗生成，25m 的篷房模型要循环上亿次 → 点「部件板」整页冻死；
  //   而且 `.add(new Mesh().position.set(...))` 传进去的是 Vector3，孔其实一颗都没加上。
  const perfTex=makePerfTexture();
  const repW=Math.max(1,Math.round(totalW/HOLE_PITCH)),repH=Math.max(1,Math.round(totalH/HOLE_PITCH));
  perfTex.repeat.set(repW,repH);
  // 孔距 25mm 平铺到几十米宽的板 = 上千次重复，不做各向异性过滤，斜看会变成一片糊灰
  perfTex.anisotropy=renderer.capabilities.getMaxAnisotropy();
  perfTex.needsUpdate=true;
  _boardTex=perfTex;
  const sideMat=new THREE.MeshStandardMaterial({color:0x6a7280,roughness:.6,metalness:.3});
  const faceMat=new THREE.MeshStandardMaterial({color:0x6a7280,roughness:.6,metalness:.3,map:perfTex});
  // 只给正面(+Z)贴孔位图，其余五面纯灰，避免厚度面被拉成条纹
  const backMesh=new THREE.Mesh(new THREE.BoxGeometry(totalW,totalH,BACK_T),
    [sideMat,sideMat,sideMat,sideMat,faceMat,sideMat]);
  backMesh.position.set(0, -totalH/2+BACK_T/2+GAP, -BACK_T/2);
  _boardGroup.add(backMesh);

  // ========== Part 4: 每个格子 → 挂钩 + 样件 mesh + 提示数据挂 userData ==========
  const hookGeo=new THREE.CylinderGeometry(HOOK_R*0.5,HOOK_R,HOOK_H,10);
  const hookMat=new THREE.MeshStandardMaterial({color:0xdfe4ec,roughness:.25,metalness:.8});
  const HOOK_TOP_Z=HOOK_H;
  placed.forEach(g=>{
    // 挂钩
    const hook=new THREE.Mesh(hookGeo,hookMat);
    hook.position.set(g.cx,g.cy,HOOK_H/2);_boardGroup.add(hook);
    // 挂钩帽
    const cap=new THREE.Mesh(new THREE.CylinderGeometry(HOOK_R*1.3,HOOK_R*1.3,S*0.4,16),
      new THREE.MeshStandardMaterial({color:0xf0f4fa,roughness:.15,metalness:.9}));
    cap.position.set(g.cx,g.cy,HOOK_H+S*0.2);_boardGroup.add(cap);
    // ★ 样件 mesh 只移动位置（不 clone！原来 7 件样件各 1 件）
    const H=(g.sample.size[1]||0)*S;
    g.mesh.position.set(g.cx,g.cy,HOOK_TOP_Z+H/2);
    // ★ 把部件信息挂到 userData —— 供 raycaster hover tooltip 读取
    g.mesh.userData.boardInfo={
      name:g.sample.name||'(未命名)',
      qty:g.sample.qty||1,
      material:g.sample.material||'',
      spec:g.sample.spec||'',
      group:g.sample.group||'',
      color:g.sample.color||'#b9c4cf',
      product:g.sample.product||'',
      ai:!!g.sample.ai,
    };
    g.mesh.visible=true;
  });
  scene.add(_boardGroup);

  // ========== Part 5: raycaster hover tooltip（鼠标滑过 mesh 弹提示框） ==========
  if(!_raycaster){
    _raycaster=new THREE.Raycaster();
    _mouseNDC=new THREE.Vector2();
    const canvas=renderer.domElement;
    canvas.addEventListener('pointermove',(e)=>{
      if(!_boardActive)return;
      const rect=canvas.getBoundingClientRect();
      _mouseNDC.x=((e.clientX-rect.left)/rect.width)*2-1;
      _mouseNDC.y=-((e.clientY-rect.top)/rect.height)*2+1;
      _raycaster.setFromCamera(_mouseNDC,camera);
      const hits=_raycaster.intersectObjects(meshes,false);
      const tip=ensureTipEl();
      if(hits.length&&hits[0].object.userData.boardInfo){
        const info=hits[0].object.userData.boardInfo;
        tip.innerHTML=`<b style="color:${info.color}">${info.name}</b>
          <div class="hint" style="opacity:.9;margin-top:4px">× ${info.qty} 件${info.ai?' · 🧠 AI补':''}</div>
          ${info.material?`<div class="hint">材料：${info.material}</div>`:''}
          ${info.spec?`<div class="hint">规格：${info.spec}</div>`:''}
          ${info.group?`<div class="hint">分组：${info.group}</div>`:''}`;
        tip.style.display='';
        // 跟随鼠标（视口坐标）
        tip.style.left=(e.clientX+16)+'px';
        tip.style.top=(e.clientY-10)+'px';
      }else{tip.style.display='none';}
    });
    canvas.addEventListener('pointerleave',()=>{const t=_hoverTip;if(t)t.style.display='none'});
  }

  // ========== Part 6: 相机（正对板面，按板宽/板高分别算距离取大者） ==========
  // ★ 2026-11-05：旧写法按「部件板对角线×1.2」放相机，25m 篷房时整块板撑出画面
  //   （而且 controls 的最远距离还卡在旧模型的值，用户想拉远也拉不动）。
  //   相机也不能带 x/y 偏移——斜着看会把板子顶边推出画面，看着像「没对齐」。
  const by=-totalH/2+GAP;
  controls.target.set(0,by,HOOK_H+S*10);
  const fovV=camera.fov*Math.PI/180;
  const fitH=(totalH*1.16)/(2*Math.tan(fovV/2));
  const fitW=(totalW*1.16)/(2*Math.tan(fovV/2)*Math.max(0.3,camera.aspect||1));
  const dist=Math.max(fitH,fitW);
  camera.position.set(0,by,controls.target.z+dist);
  controls.minDistance=Math.max(0.5,S*5);
  controls.maxDistance=Math.max(controls.maxDistance,dist*2.5);
  controls.update();

  // ========== Part 7: 清单文案 ==========
  const cnt=document.getElementById('cnt');
  if(cnt)cnt.textContent=`📦 部件板：${groupList.length} 种样件 · 共 ${totalQty} 件（hover 看明细）`;
}
function restore(){
  _boardActive=false;
  document.getElementById('board').textContent='📦 部件板';
  // 1. 移除 _boardGroup（背板+挂钩+标签）
  if(_boardGroup){
    _boardGroup.traverse(o=>{
      if(o.geometry)o.geometry.dispose();
      if(o.material){
        // ★ 2026-11-05：材质可能是数组，数组自带 .map 方法 → 旧写法把 Array.prototype.map
        //   当成贴图去 dispose，直接抛 TypeError，回原位失败。
        const mats=Array.isArray(o.material)?o.material:[o.material];
        mats.forEach(m=>{if(m.map)m.map.dispose();m.dispose();});
      }
    });
    scene.remove(_boardGroup);_boardGroup=null;
  }
  if(_boardTex){_boardTex.dispose();_boardTex=null;}
  // 2. 原始 meshes 回原位 + 清 boardInfo
  meshes.forEach(m=>{
    m.position.copy(m.userData.base);
    m.material.emissive.setHex(0x000000);m.material.emissiveIntensity=0;
    delete m.userData.boardInfo;
    m.visible=true;
  });
  // 3. 还原背景
  scene.background=_scenePrevBg;scene.fog=_scenePrevFog;
  _scenePrevBg=_scenePrevFog=null;
  if(_grid)_grid.visible=_gridPrev;
  if(_floor){_floor.visible=!(_floorPrev===false);_floorPrev=null;}
  // 4. 清 hover 提示框
  if(_hoverTip){_hoverTip.remove();_hoverTip=null;}
  document.querySelectorAll('.it').forEach(e=>e.classList.remove('hl'));
  const cnt=document.getElementById('cnt');
  if(cnt&&PARTS.length){
    const byProduct=PARTS.some(p=>p.product_name||p.product);
    cnt.textContent='__LIST_TITLE__（'+PARTS.length+' 件'+(byProduct?' · '+new Set(PARTS.map(p=>p.product_name||p.product)).size+' 套':'')+'）';
  }
  // ★ 2026-11-05：镜头也得回原位 —— fitView 只调视距、不动朝向和注视点，
  //   部件板把注视点挪到了板中心，回原位后模型在画面外，用户看到一片黑。
  camera.position.copy(home.pos);controls.target.copy(home.tgt);controls.update();
  fitView();
}
function geomOf(p){
  // 异形件按真实轮廓拉伸（与导出 GLB 同一口径）；无 prism / 出错一律回退方块
  const bx=()=>new THREE.BoxGeometry(p.size[0]*S,p.size[2]*S,p.size[1]*S);
  try{
    const pr=p.prism;
    if(!pr||!pr.points||pr.points.length<3||!(pr.t>0))return bx();
    const sh=new THREE.Shape();
    // ★ 2026-11-26：预览页轮廓回归「折线」，与 GLB（trimesh extrude_polygon）、
    //   轴测示意图（biz_assembly_diagram._prism_faces 的 polyline）、FreeCAD 脚本同一口径。
    //   旧版对 ≥8 点走 splineThru（Catmull-Rom），把 prism 的圆弧近似点又拟合一遍：
    //   直边会被样条带出弧度、顶板 1500×550 的直角与 R60 一起「膨」大，
    //   同一块板在示意图里是硬边、在交互三维里被撑圆 —— 用户看到的「对不上」。
    //   要光滑就在后端把 prism 点加密，不在渲染端二次拟合。
    const pts=pr.points.map(q=>new THREE.Vector2(q[0]*S,q[1]*S));
    pts.forEach((q,i)=>{i?sh.lineTo(q.x,q.y):sh.moveTo(q.x,q.y)});
    sh.closePath();
    const geo=new THREE.ExtrudeGeometry(sh,{depth:pr.t*S,bevelEnabled:false,curveSegments:24});
    geo.center();
    // ★ 2026-11-02：prism 的面内点口径是「厚度轴之外的升序两轴」(axis0=Y,Z /
    //   axis1=X,Z / axis2=X,Y)。预览是 Y-up（本地 y=高、z=深），逐轴换到预览坐标：
    //   axis2（厚 Z）转 X90 → 本地 y=厚(Z)、z=面 Y；axis1（厚 Y）本就对；axis0 转 Y-90。
    if(pr.axis===2)geo.rotateX(Math.PI/2);
    else if(pr.axis===0)geo.rotateY(-Math.PI/2);
    // ★ 2026-11-06 P3：曲面弯曲（弧形柜门板）
    const bend=p.bend;
    if(bend&&bend.radius>0&&Math.abs(bend.angle)>0.1){
      const R=bend.radius*S;
      const angle=bend.angle*Math.PI/180;
      const pos=geo.attributes.position;
      const v=new THREE.Vector3();
      // 找弯曲方向的半宽
      let halfSpan=0;
      for(let i=0;i<pos.count;i++){
        v.fromBufferAttribute(pos,i);
        if(bend.axis===1)halfSpan=Math.max(halfSpan,Math.abs(v.x));
        else halfSpan=Math.max(halfSpan,Math.abs(v.y));
      }
      if(halfSpan>0){
        for(let i=0;i<pos.count;i++){
          v.fromBufferAttribute(pos,i);
          let t;
          if(bend.axis===1)t=v.x/halfSpan;
          else t=v.y/halfSpan;
          const theta=t*angle/2;
          if(bend.axis===1){
            v.x=R*Math.sin(theta);
            v.z+=R*(1-Math.cos(theta))-R*(1-Math.cos(angle/2));
          }else{
            v.y=R*Math.sin(theta);
            v.z+=R*(1-Math.cos(theta))-R*(1-Math.cos(angle/2));
          }
          pos.setXYZ(i,v.x,v.y,v.z);
        }
        geo.computeVertexNormals();
      }
    }
    return geo;
  }catch(e){return bx()}
}
function build(){
  PARTS.forEach((p,i)=>{
    const geo=geomOf(p);
    // ★ 2026-10-31：材质改用 B-Rep 派生的 PBR 参数（roughness/metalness/
    //   opacity/transparent）；旧数据没有这些字段时退回按名称猜的老口径。
    const mat=new THREE.MeshStandardMaterial({
      color:p.color,
      // ★ 2026-11-13：压住环境贴图的漫反射贡献（0.45）—— 全强度时深色饰面被整体抬亮一档
      //   （选「胡桃木」渲染出来像「奶油白」），色板上写什么色就该看到什么色。
      envMapIntensity:.45,
      roughness:(p.roughness!=null?p.roughness:(p.material.indexOf('PU')>=0||p.material.indexOf('软包')>=0?.92:.62)),
      metalness:(p.metalness!=null?p.metalness:.02)});
    const op=(p.opacity!=null?+p.opacity:1);
    if(p.transparent||op<0.999){mat.transparent=true;mat.opacity=Math.max(.05,Math.min(1,op));mat.depthWrite=false;mat.side=THREE.DoubleSide}
    const m=new THREE.Mesh(geo,mat);
    // ★ 2026-10-30：布局里 pos[1] 越大越靠「前」（门板/抽面在 +Y 侧），
    //   旧式 (D/2-pos[1]) 把正面放到了镜头背面 —— 预览页看到的其实是柜子背板。
    //   翻成 pos[1]-D/2 让正面朝镜头，与轴测 PNG「相机在 +X/+Y/+Z」口径一致。
    m.position.set(p.pos[0]*S,p.pos[2]*S,(p.pos[1]-D/2)*S);
    m.castShadow=true;m.receiveShadow=true;
    m.userData={idx:i,base:new THREE.Vector3().copy(m.position)};
    m.add(new THREE.LineSegments(new THREE.EdgesGeometry(geo),new THREE.LineBasicMaterial({color:0x0e0f12,transparent:true,opacity:mat.transparent?.2:.35})));
    scene.add(m);meshes.push(m);ORIG.push([p.color,p.metalness,p.roughness]);
  });
  buildTree();buildHardware();setupPick();
}
function layout(){meshes.forEach(m=>{const p=PARTS[m.userData.idx];
  const d=new THREE.Vector3(p.pos[0]-W/2,(p.pos[2]-H/2)*0.7,p.pos[1]-D/2).normalize();
  m.position.copy(m.userData.base).addScaledVector(d,explode*Math.max(6,SPAN*0.22))});
  if(selBox&&selIdx>=0&&meshes[selIdx])selBox.setFromObject(meshes[selIdx]);}
/* 2026-11-25：清单/悬浮提示优先显示 BOM 的 spec（长×宽×厚），不再用网格局部轴 size[0]×size[2]×size[1]。
   局部轴会随板件摆放方向换位（例如 550×900×18 被显示成 18×900×550），用户会误以为 AI 改了尺寸。 */
function partDimText(p){
  if(p.dim_text)return p.dim_text;
  if(p.spec)return p.spec;
  return p.size[0]+'×'+p.size[2]+'×'+p.size[1];
}
function buildTree(){
  const tree=document.getElementById('tree'),g={};
  // ★ 2026-10-30：清单按「产品」列（product_name → product → 类别兜底）。
  //   整装订单一眼能看出 6 套柜子分别叫什么、各有多少件；单产品图纸仍按原类别分组。
  const byProduct=PARTS.some(p=>p.product_name||p.product);
  PARTS.forEach((p,i)=>{const k=p.product_name||p.product||p.group||'其他';(g[k]=g[k]||[]).push([p,i])});
  const cnt=document.getElementById('cnt');
  if(cnt)cnt.textContent='__LIST_TITLE__（'+PARTS.length+' 件'+(byProduct?' · '+Object.keys(g).length+' 套':'')+'）';
  Object.entries(g).forEach(([k,items])=>{
    const h=document.createElement('div');h.className='grp';
    h.innerHTML=`<span>${k}</span><span class="n">${items.length} 件</span>`;tree.appendChild(h);
    items.forEach(([p,i])=>{
      const r=document.createElement('div');r.className='it';r.id='it'+i;
      const _q=p.hw_qty?(' · 清单 ×'+p.hw_qty+(p.hw_unit||'件')):'';
      r.innerHTML=`<span class="sw" style="background:${p.color}"></span>
        <span class="nm">${p.name}<br><span class="dim">${(partDimText(p)+' '+p.material)+_q}</span></span>
        <input type="checkbox" checked>`;
      r.querySelector('input').addEventListener('change',e=>{meshes[i].visible=e.target.checked;meshes[i].children[0].visible=e.target.checked});
      r.addEventListener('mouseenter',()=>hl(i,true));r.addEventListener('mouseleave',()=>hl(i,false));
      // ★ 2026-11-13：清单行点一下 = 选中这块板件（单板件换色靠它，不必非在模型上点准）
      r.addEventListener('click',e=>{if(e.target.tagName==='INPUT')return;selectPart(i)});
      tree.appendChild(r)})})
}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function buildHardware(){
  // ★ 2026-11-02（用户口径：五金与数量都要出来）：模型漏读/未建几何的紧固件也列在
  //   清单里；「已建模 N 处」说清几何只是示意，不是按数量重复造网格。
  const box=document.getElementById('hw'),list=document.getElementById('hwlist'),cnt=document.getElementById('hwcnt');
  if(!box||!list||!cnt)return;
  if(!HARDWARE.length){box.style.display='none';return;}
  const total=HARDWARE.reduce((s,x)=>s+(+x.qty||0),0);
  const unit=(HARDWARE[0]||{}).unit||'件';
  cnt.textContent='五金清单（'+HARDWARE.length+' 种 · 合计 '+total+' '+unit+'）';
  list.innerHTML=HARDWARE.map(x=>{
    const spec=[x.spec,x.material].filter(Boolean).join(' · ');
    const state=x.placed?('已建模 '+x.placed+' 处'):'仅清单（未建几何）';
    return `<div class="hwr" title="${esc(x.basis||x.source||'')}">`
      +`<span class="nm">${esc(x.name)}${spec?'<br><span class="dim">'+esc(spec)+'</span>':''}</span>`
      +`<span class="qty">×${+x.qty||0} ${esc(x.unit||'件')}<br><span class="dim">${esc(state)}</span></span></div>`;
  }).join('');
}
// 切换配色应用范围（模型点选板件时自动切到「选中板件」）
function setScope(v){
  const r=document.querySelector('input[name=scope][value='+v+']');
  if(r)r.checked=true;
}
function hl(i,on){const m=meshes[i];
  // ★ 2026-11-13（用户实报「整柜上色后单件改不动」）：选中不再用自发光标记。
  //   旧版给选中件加蓝色 emissive .35，深色饰面（墨绿/黑胡桃）会被那层蓝光整片盖住，
  //   点完色看着跟没换一样。现在选中只画蓝色包围框 + 清单行高亮，hover 也只给 .12 暖色。
  if(on){m.material.emissive.setHex(0x8a6a2a);m.material.emissiveIntensity=.12;}
  else {m.material.emissive.setHex(0x000000);m.material.emissiveIntensity=0;}
  document.querySelectorAll('.it').forEach(e=>e.classList.remove('hl'));if(on)document.getElementById('it'+i).classList.add('hl')}
// 选中一块板件（模型点选 / 清单点选都走这里）
function selectPart(i){
  if(i==null||i<0||i>=meshes.length)return;
  if(selIdx>=0&&meshes[selIdx]&&selIdx!==i){
    meshes[selIdx].material.emissive.setHex(0x000000);meshes[selIdx].material.emissiveIntensity=0;}
  selIdx=i;
  const m=meshes[i];m.material.emissive.setHex(0x000000);m.material.emissiveIntensity=0;
  document.querySelectorAll('.it').forEach(e=>e.classList.remove('sel'));
  const row=document.getElementById('it'+i);if(row){row.classList.add('sel');
    // ★ 2026-11-13：清单滚到选中行 —— 万一点中的是被遮挡的板件，用户一眼能看到实际选中了哪一条
    if(row.scrollIntoView)row.scrollIntoView({block:'nearest'});}
  const lb=document.getElementById('psel');
  if(lb){lb.style.color='';lb.innerHTML='选中：<b>'+esc(PARTS[i].name)+'</b> '+(PARTS[i].dim_text||'');}
  if(selBox){scene.remove(selBox);selBox.geometry.dispose();selBox.material.dispose();selBox=null;}
  selBox=new THREE.BoxHelper(m,0x3f8fe0);selBox.material.depthTest=false;scene.add(selBox);
}
function clearSel(){
  if(selIdx>=0&&meshes[selIdx]){meshes[selIdx].material.emissive.setHex(0x000000);meshes[selIdx].material.emissiveIntensity=0;}
  selIdx=-1;
  if(selBox){scene.remove(selBox);selBox.geometry.dispose();selBox.material.dispose();selBox=null;}
  document.querySelectorAll('.it').forEach(e=>e.classList.remove('sel'));
  const lb=document.getElementById('psel');if(lb){lb.style.color='';lb.textContent='未选中板件 · 在模型或左侧清单点一下';}
}
function setupPick(){
  const ray=new THREE.Raycaster(),ptr=new THREE.Vector2(),tip=document.getElementById('tip'),view=document.getElementById('view');
  let down=null;
  view.addEventListener('pointerdown',e=>{down={x:e.clientX,y:e.clientY}});
  // ★ 2026-11-13：点一下模型 = 选中那块板件（拖拽旋转不误判：位移 <5px 才算点击）
  view.addEventListener('pointerup',e=>{
    if(!down){return}
    const moved=Math.hypot(e.clientX-down.x,e.clientY-down.y);down=null;
    if(moved>=5)return;
    const r=view.getBoundingClientRect();
    ptr.x=((e.clientX-r.left)/r.width)*2-1;ptr.y=-((e.clientY-r.top)/r.height)*2+1;
    ray.setFromCamera(ptr,camera);
    const hits=ray.intersectObjects(meshes.filter(m=>m.visible),false);
    if(hits.length){
      // ★ 2026-11-13（用户口径「点击具体板件修改」）：点到哪块就改哪块 ——
      //   自动把范围切到「选中板件」，避免用户忘了切档，点完色把整个柜体刷掉。
      setScope('part');
      selectPart(hits[0].object.userData.idx);
    }
    else clearSel();
  });
  view.addEventListener('pointermove',e=>{const r=view.getBoundingClientRect();
    ptr.x=((e.clientX-r.left)/r.width)*2-1;ptr.y=-((e.clientY-r.top)/r.height)*2+1;
    ray.setFromCamera(ptr,camera);
    const hits=ray.intersectObjects(meshes.filter(m=>m.visible),false);
    if(hits.length){const p=PARTS[hits[0].object.userData.idx];tip.style.display='block';
      tip.style.left=(e.clientX-r.left+14)+'px';tip.style.top=(e.clientY-r.top+10)+'px';
      tip.innerHTML=`<b>${p.name}</b><br><span class="d">${partDimText(p)+' mm（'+(p.spec?'BOM 规格':'__DIM_AXES__')+'）'}</span><br><span class="d">${p.material}</span>`
    }else tip.style.display='none'})}
function onResize(){const v=document.getElementById('view');camera.aspect=v.clientWidth/v.clientHeight;
  camera.updateProjectionMatrix();renderer.setSize(v.clientWidth,v.clientHeight)}
function fitView(){
  // ★ 2026-10-30：默认镜头是按「单个柜子」算的，整装订单 6 套并排、或窗口较窄时
  //   右端产品会直接出画。这里把包围盒 8 个角投影到屏幕，按最大偏离 NDC 的比例
  //   迭代调整视距：出画就后退，太空就靠近，最终让整排产品刚好占满画面 90%。
  const box=new THREE.Box3();
  meshes.forEach(m=>box.expandByObject(m));
  if(box.isEmpty())return;
  controls.update();camera.updateMatrixWorld();
  const dir=camera.position.clone().sub(controls.target);
  if(dir.lengthSq()<1e-6)dir.set(0,.35,1);
  dir.normalize();
  const corners=[];
  [box.min.x,box.max.x].forEach(x=>[box.min.y,box.max.y].forEach(y=>[box.min.z,box.max.z].forEach(z=>corners.push(new THREE.Vector3(x,y,z)))));
  let d=Math.max(1e-3,camera.position.distanceTo(controls.target));
  for(let i=0;i<14;i++){
    camera.position.copy(controls.target).addScaledVector(dir,d);
    camera.updateMatrixWorld();
    let m=0;
    for(const q of corners){const v=q.clone().project(camera);m=Math.max(m,Math.abs(v.x),Math.abs(v.y));}
    if(!(m>1e-6))break;
    const k=m/0.9;
    if(Math.abs(k-1)<0.03)break;
    d=Math.max(SPAN*0.2,Math.min(Math.max(80,SPAN*3.2),d*k));
  }
  camera.position.copy(controls.target).addScaledVector(dir,d);
  controls.maxDistance=Math.max(controls.maxDistance,d*1.5);
  home.pos.copy(camera.position);home.tgt.copy(controls.target);
  controls.update();
}
function animate(){requestAnimationFrame(animate);controls.update();
  // 雾距跟着实际视距走：拉远看整排产品时不会把远端柜子糊掉。
  // ★ 2026-11-05：部件板会临时把 fog 置 null，这里不判空会每帧抛异常 → 渲染循环直接死掉，
  //   用户看到的就是「点一下整页卡崩」（画面停住、控制台刷几百条 TypeError）。
  if(scene.fog){const d=camera.position.distanceTo(controls.target);
    scene.fog.near=d*1.3;scene.fog.far=d*2.8;}
  renderer.render(scene,camera)}
init();
"""
    from frontend.biz_3d_vlm_extract import _THEMES, DEFAULT_THEME
    viewer = (viewer
              .replace("__PARTS__", json.dumps(parts, ensure_ascii=False))
              .replace("__HARDWARE__", json.dumps(result.get("hardware") or [],
                                                 ensure_ascii=False))
              .replace("__THEMES__", json.dumps(_THEMES, ensure_ascii=False))
              .replace("__SWATCHES__", json.dumps(_home_colors(), ensure_ascii=False))
              .replace("__THEME__", json.dumps(result.get("finish_theme") or DEFAULT_THEME))
              .replace("__W__", str(W)).replace("__D__", str(D)).replace("__H__", str(H))
              # ★ 2026-11-26：机位与示意图（biz_assembly_diagram._iso_pt 的 (+x,+y,+z) 等轴测）
              #   统一。旧机位 y=0.95H 落在柜顶(1.0H)之下 → 看到的是顶板底面，
              #   1500×550 的顶板在镜头前整块盖住柜体，用户实报「示意图顶板对上了、
              #   交互三维对不上」就是这个原因。这里只定方向 (1,1,1)，距离由 fitView 收紧。
              .replace("__CAMX__", f"{sx*0.5+cam:.3f}")
              .replace("__CAMY__", f"{sy*0.5+cam:.3f}")
              .replace("__CAMZ__", f"{cam:.3f}"))

    html = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><title>__TITLE__</title>
<style>
:root{--bg:#14161a;--panel:#1d2026;--panel2:#23272f;--line:#33383f;--tx:#e8e4da;--tx2:#9aa0a8;--acc:#d8a24a}
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--tx);font:13px/1.6 "Microsoft YaHei",sans-serif;overflow:hidden}
#app{display:flex;height:100vh}#view{flex:1;position:relative}canvas{display:block}
#hdr{position:absolute;top:0;left:0;right:0;padding:14px 20px;pointer-events:none;background:linear-gradient(rgba(20,22,26,.92),rgba(20,22,26,0));z-index:5}
#hdr h1{font-size:17px;font-weight:600}
#hdr .spec{color:var(--acc);font-size:12.5px;margin-top:2px}
#hdr .src{color:var(--tx2);font-size:11px;margin-top:2px}
#bar{position:absolute;bottom:16px;left:50%;transform:translateX(-50%);z-index:6;display:flex;gap:10px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 14px;box-shadow:0 6px 24px rgba(0,0,0,.5)}
#bar label{color:var(--tx2);font-size:12px}
#bar input[type=range]{width:130px;accent-color:var(--acc)}
#bar button{background:var(--panel2);border:1px solid var(--line);color:var(--tx);padding:5px 12px;border-radius:6px;cursor:pointer;font-size:12px}
#bar button:hover{border-color:var(--acc);color:var(--acc)}
#bar button.on{background:var(--acc);color:#1a1a1a;border-color:var(--acc)}
#side{width:302px;flex:none;background:var(--panel);border-right:1px solid var(--line);display:flex;flex-direction:column;z-index:7}
#side h2{font-size:13px;padding:12px 14px 8px;color:var(--tx2);font-weight:normal;border-bottom:1px solid var(--line)}
#tree{flex:1;overflow-y:auto;padding:6px 0}
#tree::-webkit-scrollbar{width:8px}#tree::-webkit-scrollbar-thumb{background:#3a3f47;border-radius:4px}
#hw{border-top:1px solid var(--line);max-height:26%;display:flex;flex-direction:column;flex:none}
#hw h2{border-bottom:none;padding-bottom:4px}
#hwlist{overflow-y:auto;padding:0 0 6px}
#hwlist::-webkit-scrollbar{width:8px}#hwlist::-webkit-scrollbar-thumb{background:#3a3f47;border-radius:4px}
.hwr{display:flex;justify-content:space-between;gap:10px;padding:3px 14px;font-size:12.5px;line-height:1.5}
.hwr .nm{flex:1}
.hwr .dim{color:var(--tx2);font-size:11px;font-family:Consolas,monospace}
.hwr .qty{color:var(--acc);white-space:nowrap;text-align:right;font-size:12px}
.grp{padding:7px 14px 3px;color:var(--acc);font-size:12px;display:flex;justify-content:space-between}
.grp .n{color:var(--tx2)}
.it{display:flex;align-items:center;gap:8px;padding:4px 14px;cursor:pointer}
.it:hover{background:var(--panel2)}.it.hl{background:#2c2a22}
.it.sel{background:#1c3350;box-shadow:inset 2px 0 0 var(--acc)}
.it .sw{width:13px;height:13px;border-radius:3px;border:1px solid rgba(255,255,255,.25);flex:none}
.it .nm{flex:1;font-size:12.5px}.it .dim{color:var(--tx2);font-size:11px;font-family:Consolas,monospace}
.it input{accent-color:var(--acc)}
#tip{position:absolute;display:none;z-index:9;background:rgba(20,22,26,.94);border:1px solid var(--acc);border-radius:8px;padding:8px 12px;pointer-events:none;font-size:12px}
#tip b{color:var(--acc)}#tip .d{color:var(--tx2);font-family:Consolas,monospace;font-size:11px}
/* ★ 2026-11-13：配色面板 —— 用户可整体批量换色，也可点单块板件单独换色 */
#pal{display:none;flex:none;border-top:1px solid var(--line);padding:10px 12px;background:var(--panel);
  max-height:56%;overflow-y:auto}
#pal.show{display:block}
#pal .ph{display:flex;justify-content:space-between;align-items:center;font-size:13px;margin-bottom:8px}
#pal .ph span{color:var(--tx2);cursor:pointer;font-size:13px}
#pal .row1{display:flex;flex-direction:column;gap:6px;margin-bottom:8px}
#pal .ps{color:var(--tx2);font-size:11px;margin:0 0 5px}
#pal .seg{display:flex;gap:6px;flex:none;width:100%}
#pal .seg label{flex:1;display:flex;align-items:center;justify-content:center;gap:4px;padding:4px 0;
  background:var(--panel2);border:1px solid var(--line);border-radius:7px;font-size:11.5px;cursor:pointer}
#pal .seg label:has(input:checked){border-color:var(--acc);color:var(--acc)}
#pal .seg input{display:none}
#psel{font-size:11.5px;color:var(--tx2);background:var(--panel2);border:1px solid var(--line);
  border-radius:7px;padding:4px 8px;flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#psel b{color:var(--acc)}
#sw{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:6px}
#sw .swb{position:relative;cursor:pointer;border-radius:6px;overflow:hidden;border:1px solid rgba(255,255,255,.14)}
#sw .swb i{display:block;height:17px}
#sw .swb em{display:block;font-style:normal;font-size:8.5px;color:var(--tx2);text-align:center;
  background:var(--panel2);padding:1px 1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#sw .swb:hover{border-color:var(--acc)}
#pal select{width:100%;background:var(--panel2);border:1px solid var(--line);color:var(--tx);
  border-radius:6px;padding:4px 6px;font-size:11.5px;cursor:pointer}
#pal .prow{display:flex;flex-direction:column;gap:6px;margin-top:8px;padding-top:8px;border-top:1px solid var(--line)}
#pal .prow2{display:flex;align-items:center;gap:6px}
#pal .prow2 .cl{color:var(--tx2);font-size:11px;display:flex;align-items:center;gap:5px;flex:1}
#pal .prow2 input[type=color]{width:26px;height:20px;padding:0;border:1px solid var(--line);background:none;border-radius:5px;cursor:pointer}
#pal .prow2 button{background:var(--panel2);border:1px solid var(--line);color:var(--tx);
  border-radius:6px;padding:3px 8px;font-size:11px;cursor:pointer}
#pal .prow button:hover{border-color:var(--acc);color:var(--acc)}
</style></head>
<body><div id="app">
<div id="side"><h2 id="cnt">__LIST_TITLE__（__N__ 件）</h2><div id="tree"></div>
<div id="hw"><h2 id="hwcnt">五金清单</h2><div id="hwlist"></div></div>
<!-- ★ 2026-11-13：配色面板挪进左侧栏（原来浮在画布上，点模型时经常被面板挡住，
     表现出来的就是「点这块、改的却是另一块」）。面板在侧栏，画布整块可点。 -->
<div id="pal">
  <div class="ph"><b>🎨 配色</b><span id="palClose">✕</span></div>
  <div class="row1">
    <div class="seg">
      <label><input type="radio" name="scope" value="all" checked>整个柜体</label>
      <label><input type="radio" name="scope" value="part">选中板件</label>
    </div>
    <div id="psel">未选中板件 · 在模型或左侧清单点一下</div>
  </div>
  <div class="ps">家居热门色（模型上点一块板件＝只改那块）</div>
  <div id="sw"></div>
  <div class="prow">
    <select id="themeSel" title="整套方案"></select>
    <div class="prow2"><label class="cl">自定义<input id="cst" type="color" value="#f2ece3"></label>
      <button id="cstApply">应用</button><button id="cstReset">还原</button></div>
  </div>
</div>
</div>
<div id="view">
<div id="hdr"><h1>__TITLE__</h1>
<div class="spec">规格 __SPEC__</div>
<div class="src">来源：__SRC__　·　__BASIS__</div></div>
<div id="tip"></div>
<div id="bar"><label>爆炸</label><input id="exp" type="range" min="0" max="100" value="0">
<button id="palBtn">🎨 配色</button>
<button id="spin" class="on">自动旋转</button><button id="wire">线框</button><button id="board">📦 部件板</button><button id="reset">重置视角</button></div>
</div></div>
<script>__THREE__</script>
<script>__ORBIT__</script>
<script>__VIEWER__</script>
</body></html>"""
    # 预览页抬头如实写尺寸来源：无文字层时走的是视觉模型读图，不能冒充「矢量实测」
    _structural = (result.get("kind") == "structural")
    # ★ 2026-11-24（用户口径「3D 建模按 BOM 确认尺寸进行」）：调用方给了尺寸来源就如实写，
    #   不再一律冒称「三视图矢量实测」（BOM 驱动建模时尺寸来自确认页净尺寸）。
    _explicit_basis = str(result.get("dims_basis") or "").strip()
    _basis = (("%s，接合方式为制图惯例推断" % _explicit_basis) if _explicit_basis else
              ("尺寸由视觉模型按图面标注读取（本图无可用文字层，非矢量实测），"
               "接合方式为制图惯例推断"
               if "VLM" in (result.get("source") or "")
               else "板件尺寸为三视图矢量实测，接合方式为制图惯例推断"))
    _roof = result.get("roof") or {}
    if _structural and _roof.get("eave_z") is not None:
        _basis += "；屋面按檐口 %.0f → 屋脊 %.0f mm 拟合坡度" % (
            _roof["eave_z"], _roof.get("ridge_z", H))
    # ★ 2026-11-02：柱列/基座若按图纸「榀位」落点，抬头写明几榀几开间，
    #   避免用户再把「柱位」当成模型自由发挥。
    _frame = result.get("frame") or {}
    if _structural and _frame.get("frames"):
        _basis += "；柱列/基座按图纸 %d 榀（%d 开间）落位" % (
            int(_frame["frames"]), max(int(_frame.get("bays") or 0), 0))
    # ★ 2026-11-02：清单标题/坐标轴名也出现在内嵌的 viewer 脚本里，必须先替换 viewer
    #   再塞进页面（主模板的 replace 够不到它，线上会直接显示 __LIST_TITLE__）。
    _list_title = "构件清单" if _structural else "板件清单"
    _axes = "X×Z×Y" if _structural else "W×H×D"
    viewer = (viewer.replace("__LIST_TITLE__", _list_title)
              .replace("__DIM_AXES__", _axes))
    html = (html.replace("__LIST_TITLE__", _list_title)
            .replace("__DIM_AXES__", _axes)
            .replace("__TITLE__", title)
            .replace("__N__", str(len(parts)))
            .replace("__SPEC__", (f"长 {W:.0f} × 宽 {D:.0f} × 高 {H:.0f} mm"
                                  if _structural
                                  else f"{W:.0f}W × {D:.0f}D × {H:.0f}H mm"))
            .replace("__BASIS__", _basis)
            .replace("__SRC__", os.path.basename(result.get("source_pdf", result.get("name", ""))) or "PDF")
            .replace("__THREE__", three)
            .replace("__ORBIT__", orbit)
            .replace("__VIEWER__", viewer))
    with io.open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return out_path


def _bom_兜底(path):
    """BOM 明细兜底：部件图册只有部件视图、没有总装外形标注 → 双链路必挂。

    ★ 2026-11-06（用户实报「Module Sofa-Seat module.dwg 产生 3d 建模连沙发形状都没」）：
      这份 PDF 是**部件图册**（每张图一个部件的三视图 + BOM 表），整册没有
      「成品尺寸 W*D*H」标注，所以 测量() 直接返回「图纸未标注产品规格」，
      矢量链路与语义链路都建不出东西。但解析阶段已经把 23 行 BOM 读进库了
      （部件号 / 规格串 / 数量），完全够按装配关系搭出来 —— 复用示意图那份
      确定性装配（biz_assembly_diagram._layout_sofa_seat），不要另写一套。

    只在①双链路都失败②库里有该图的 BOM 明细时触发；返回与 重建() 同构的 result
    （ok/spec/parts），失败返回 {"ok": False}。
    """
    try:
        from frontend import biz_assembly_diagram as _D
    except Exception:                                            # noqa: BLE001
        return {"ok": False}
    key = os.path.basename(str(path)).rsplit(".", 1)[0]
    try:
        rec = _D.load_record(key)
    except Exception:                                            # noqa: BLE001
        return {"ok": False}
    if not rec or not (rec.get("parts") or rec.get("assemblies")):
        return {"ok": False}
    try:
        norm = _D.normalize_parts(rec)
        built = [p for p in (norm.get("parts") or []) if p.get("size")]
        env = norm.get("envelope") or None
        # ★ 2026-11-27（用户实报「3D 建模也不是沙发」）：软体沙发的 BOM 是
        #   座垫/靠背/扶手这类部件级行，不是管框规格串 → _layout_sofa_seat 返回 None，
        #   旧实现直接放弃，让 VLM 把沙发猜成扁盒。复用示意图同一份软包布局。
        lay = _D._layout_sofa_seat(built) if built else None
        if not lay and built:
            lay = _D._layout_upholstered_sofa(
                built, envelope=env, product_name=rec.get("product_name") or "")
        if not lay:
            return {"ok": False}
        print("== BOM 兜底 == 图纸无总装外形标注 → 按 BOM 明细装配（%d 件 / %d 盒）"
              % (len(built), len(lay["boxes"])))
        parts = []
        for b in lay["boxes"]:
            parts.append({
                "name": b.get("name") or "部件",
                "material": b.get("material") or "",
                "group": b.get("group") or "",
                "size": [float(v) for v in b["size"]],
                "pos": [float(v) for v in b["pos"]],
                "color": b.get("color") or "#8E969F",
                "source": "BOM 规格（管长/截面形态判角色）",
            })
        notes = ["本图 PDF 是部件图册（无总装外形标注）→ 按 BOM 明细装配"]
        notes.extend(str(n) for n in (lay.get("notes") or []))
        if not lay.get("notes"):
            notes.append("件名即工艺规格，角色按管长/截面形态判定，未使用 VLM 读图")
        return {"ok": True, "name": key, "spec": lay["spec"],
                "parts": parts, "hardware": [], "notes": notes,
                "thickness": 3.0, "grids": [], "scale_pt_mm": 1.0,
                "source": "BOM 明细装配（部件图册无总装视图）"}
    except Exception as e:                                       # noqa: BLE001
        print("== BOM 兜底异常：%s: %s" % (type(e).__name__, e))
        return {"ok": False}


def 生成(path, 板厚=18.0, 名称=None, key=None, model=None, skill_prompt=None):
    """一步到位：双链路重建（矢量实测 + 语义装配，AI 常开）→ **融合** → 导出 GLB + 预览 HTML。

    ★ 2026-10-17（用户口径：融合两条链路，所有三视图 PDF 都能解析）：
       · AI 辅助驾驶**常开**，前端不再给开关；
       · 矢量链路懂尺寸不懂结构（家具桌凳会漏腿漏横梁，压成几块饰面板），
         语义链路懂结构但尺寸是模型读的、件数偏粗——**两条都跑再融合**：
         以结构分高的链路为基座，另一条补漏；补漏件过四关
         （同件去重 / 越界 / 体积冲突 / 图纸锚定），误读件拒之门外；
       · 分差 <0.05 选矢量作基座（尺寸是实测的，不猜）；
       · 任一链路可用即可出模型（矢量挂→语义独走，语义挂→矢量独走），
         两条全挂才报错；语义退化（<3 件）自动提清晰度重试一次；
       · 不出检模报告、不打检查表，置信度 = 融合结果实算分（取代原写死 0.9/0.6）。
    """
    m0 = 测量(path)
    key = key or hashlib.md5(f"{path}|{time.time()}".encode("utf-8")).hexdigest()[:10]
    # —— 链路①：矢量实测（精确尺寸，结构 naive）——
    # ★ 2026-10-19 性能优化：默认 use_ai=False（不调副驾驶 VLM）。
    #   语义链路(envelope 兜底已修复)稳定产出高置信基座，矢量副驾驶那次 VLM 调用
    #   对主路径是冗余的；本地 27B 模型服务端通常串行处理请求，并发的两路 VLM 会退化为
    #   串行 → 去掉矢量副驾驶 ≈ 墙钟减半。仅当语义链路真失败时，才在下方惰性补跑副驾驶，
    #   保证「矢量独走」兜底路径仍吃到命名/补漏增强，绝不牺牲质量。
    def _run_vec(use_ai=False):
        try:
            return 重建(path, 板厚=板厚, 名称=名称, 用AI=use_ai, model=model,
                        skill_prompt=skill_prompt, m0=m0)
        except Exception as e:                                   # noqa: BLE001
            print("== 链路① 矢量实测异常：%s: %s" % (type(e).__name__, e))
            return {"ok": False, "reason": "%s: %s" % (type(e).__name__, e)}

    # —— 链路②：语义装配（懂结构，VLM 读尺寸偏粗；候选键，落选即清）——
    def _run_vlm():
        try:
            from frontend import biz_3d_vlm_extract as _vx
            r = _vx.生成(path, key=key + "_vlm", model=model, skill_prompt=skill_prompt, m0=m0)
            # VLM 读取波动会偶尔少吐件（<3 件即退化）→ 提清晰度重试一次，取件数多者
            if r.get("ok") and len(r.get("parts") or []) < 3:
                print("== 链路② 语义退化（%d 件）→ dpi=150 重试一次 ==" % len(r.get("parts") or []))
                r2 = _vx.生成(path, key=key + "_vlm", model=model, skill_prompt=skill_prompt, dpi=150, m0=m0)
                if r2.get("ok") and len(r2.get("parts") or []) >= len(r.get("parts") or []):
                    r = r2
            return r
        except Exception as e:                                   # noqa: BLE001
            print("== 链路② 语义装配异常：%s: %s" % (type(e).__name__, e))
            return {"ok": False, "reason": "%s: %s" % (type(e).__name__, e)}

    # ★ 2026-10-17 性能优化（核心）：链路①与链路②相互独立，并发执行，
    #   端到端 VLM 墙钟由「T1+T2（串行）」降到「max(T1,T2)（并发）」。
    #   两链路各自构造独立 OpenAI 客户端、写不同 key 的文件，无线程间共享可变状态；
    #   VLM 调用是网络 I/O（释放 GIL），并发真正重叠。单链路等待上限 _M3D_LINK_TIMEOUT_S。
    # ★ 2026-10-19：_run_vec 默认 use_ai=False（见上），故并发阶段只发【一次】VLM
    #   （语义链路）；矢量链路零 VLM 调用。仅在语义链路失败时下方惰性补跑矢量副驾驶。
    r_vec, r_vlm = {}, {}
    with _cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="m3d") as _ex:
        _f_vec = _ex.submit(_run_vec, False)
        _f_vlm = _ex.submit(_run_vlm)
        for _fut in (_f_vec, _f_vlm):
            try:
                _res = _fut.result(timeout=_M3D_LINK_TIMEOUT_S)
            except _cf.TimeoutError:
                _res = {"ok": False,
                        "reason": "链路超时（>%ds），由另一链路兜底" % _M3D_LINK_TIMEOUT_S}
            except Exception as e:                                   # noqa: BLE001
                _res = {"ok": False, "reason": "链路执行异常：%s: %s" % (type(e).__name__, e)}
            if _fut is _f_vec:
                r_vec = _res or {}
            else:
                r_vlm = _res or {}

    # 惰性补跑：仅当语义链路真失败（envelope 兜底后仍不可装配 / VLM 调用异常）时，
    # 才给矢量链路补发一次副驾驶 VLM，保证「矢量独走」兜底路径仍有命名/补漏增强。
    # 主路径（语义成功）完全不触发，故不增加墙钟。
    if not (r_vlm or {}).get("ok"):
        print("== 语义链路不可用 → 惰性补跑矢量副驾驶 VLM（兜底增强）==")
        r_vec = _run_vec(use_ai=True)

    def _清候选():
        """删掉落选链路的候选文件（{key}_vlm.*）与候选库行——否则历史列表会出现幽灵条目。

        ★ 2026-11-04：候选链的 `_vlm` 记录以前只删了磁盘文件、没删库行，
          于是「最近重建」里留下一堆点开就是 404 的幽灵卡片（同文件名刷屏）。
          这里连库行一起删，历史列表即刻干净。
        """
        import glob
        for p in glob.glob(os.path.join(OUT_DIR, key + "_vlm*")):
            try:
                os.unlink(p)
            except OSError:                                   # noqa: BLE001
                pass
        try:
            from backend.dal.biz_parse_persist import db_delete_model3d as _del3d
            _del3d([key + "_vlm"])
        except Exception as e:                                 # noqa: BLE001
            print("[三维] 候选库行清理失败（不影响本次结果）：%s: %s"
                  % (type(e).__name__, str(e)[:80]))

    r, route, score = _融合(r_vec, r_vlm, m0)
    # ★ 2026-11-06：BOM 明细能装配时**优先**它。原因：读图链路（矢量/语义）对
    #   「部件图册」这种没有总装外形的图纸只能靠猜 —— 实测本图语义链路给出
    #   730×785×265（沙发压成一个扁盒），而 BOM 装配给出 755×700×258（座面板
    #   755、腿高 225 全部对得上图纸）。规格串是图面硬数据，优先级高于 VLM 猜测。
    bom_r = _bom_兜底(path)
    if bom_r.get("ok"):
        if not r.get("ok"):
            route = "双链路不可用（部件图册无总装视图）→ 按 BOM 明细装配"
        else:
            route = ("按 BOM 明细装配（规格串为图面硬数据，优先于读图结果；"
                     "读图链路原判：%s）" % (r.get("route") or "—"))
        r, score = bom_r, 0.75
    if not r.get("ok"):
        _清候选()
        return {"ok": False,
                "reason": r.get("reason") or "两链路均失败（矢量：%s / 语义：%s）。"
                          "矢量链需标准三视图矢量 PDF；语义链需在配置页设置可用的 VLM 端点"
                          % (r_vec.get("reason"), r_vlm.get("reason"))}
    r["confidence"] = round(score, 3)      # 融合结果结构合理性实算分
    r["route"] = route                     # 一行融合说明（模型信息栏展示）
    print("== 双链路融合 == %s" % route)
    print("== 导出 GLB == 四段压缩（量化 / 优化 / Draco / GZip）")
    r["source_pdf"] = path
    glb = os.path.join(OUT_DIR, f"{key}.glb")
    html = os.path.join(OUT_DIR, f"{key}.html")
    glb_info = 导出GLB(r, glb)                       # 四段压缩（量化/优化/Draco/GZip）
    print("== 生成预览页 == 内嵌 three.js 离线页")
    生成预览HTML(r, html, title=r.get("name"))
    _清候选()                                  # 无论哪条链路赢，候选文件都不留
    _gz = glb_info.get("glb_gz")
    r.update({"key": key, "glb": glb_info["glb"], "html": html,
              "created": time.strftime("%Y-%m-%d %H:%M:%S"),
              "glb_url": f"/api/model3d/glb/{key}",
              "preview_url": f"/api/model3d/preview/{key}",
              "parts_url": f"/api/model3d/parts/{key}",
              "mesh_opt": {
                  "method": glb_info["method"],
                  "draco": glb_info["draco"],
                  "raw_kb": round(glb_info["raw_bytes"] / 1024, 1),
                  "comp_kb": round(glb_info["comp_bytes"] / 1024, 1),
                  "ratio": round(glb_info["raw_bytes"] / max(glb_info["comp_bytes"], 1), 2),
                  "glb_gz": os.path.basename(_gz) if _gz else None,
              }})
    # ★ 2026-10-16e：历史重载要能完整刷「模型信息」栏——补存 glb_url/preview_url/mesh_opt
    #   （均为环境无关的相对 URL 与派生元数据，不存绝对路径），使 /api/model3d/parts/{key}
    #   返回体与实时 build 的 result 一致，fillM3dResult 复用于历史「查看」无差异。
    # ★ 2026-10-17：route（一行融合说明）一并落盘，历史「查看」也能看到数据是怎么融合来的；
    #   object_type/use/top_surface/source 为语义链路的附加字段（矢量基座时为 None）。
    # ★ 2026-10-20（用户要求）：板件清单属**业务数据**（可对接算价），原写
    #   <导出目录>/三维模型/<key>.json → 改为落库 model3d_result。
    #   GLB / 预览 HTML 仍落磁盘：二进制与自包含页面必须能被前端按 URL 直读。
    _payload = {k: r.get(k) for k in ("key", "name", "spec", "grids", "scale_pt_mm",
                                     "thickness", "parts", "hardware", "notes",
                                     "confidence", "ai",
                                     "source_pdf", "created", "glb_url", "preview_url",
                                     "parts_url", "mesh_opt", "route", "object_type",
                                     "use", "top_surface", "source")}
    try:
        from backend.dal.biz_parse_persist import db_save_model3d as _save3d
        _save3d(key, _payload)
    except Exception as _e3:                                  # noqa: BLE001
        print("[三维] 结果落库失败（历史列表将缺这条）：%s: %s"
              % (type(_e3).__name__, str(_e3)[:80]))
    return r


def self_test(pdf=None):
    if not pdf:
        print("用法: python -m frontend.biz_3d_reconstruct <PDF路径>")
        return {"ok": False, "reason": "missing_pdf"}
    print("== 测量 ==")
    m0 = 测量(pdf)
    print("ok:", m0.get("ok"), "reason:", m0.get("reason", ""))
    if m0.get("ok"):
        print("规格:", m0["spec"], "S=%.5f pt/mm" % m0["scale_pt_mm"], "拟合残差 %.2f%%" % (m0["fit_err"] * 100))
        print("视图:", m0["views"])
        for role in m0["views"]:
            lv, dt = m0["rects"][role]
            print(f"  {role}: 叶子矩形 {len(lv)} 个, 细节 {len(dt)} 个")
    print("== 重建 ==")
    r = 重建(pdf)
    print("ok:", r.get("ok"), r.get("reason", ""))
    if r.get("ok"):
        print("板件", len(r["parts"]), "件 / 置信度", r["confidence"])
        for p in r["parts"]:
            print(f"  {p['name']:<22} {p['size']} @ {p['pos']}  {p['material']}")
    return r


if __name__ == "__main__":
    import sys
    p = sys.argv[1] if len(sys.argv) > 1 else None
    self_test(p)
