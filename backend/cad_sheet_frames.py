# -*- coding: utf-8 -*-
"""「整张图纸块」识别 —— 没有标准图框块的图纸，按大块切出 N 张图纸（2026-10-29）

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
为什么要有这个模块（用户实测 WPDZ-2022-12.28整装图纸订单.dwg）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
这张图有 6 个产品（主卧L型衣柜 / 次卧衣柜 / 客厅衣柜 / 餐边柜 / 鞋柜 / 阳台柜），
每个产品占 2 张图（上下两排，同一列）。但：

  · 没有「图框块」  —— 块名不叫图框，detect_frames 认不出（返回 0）；
  · 图框也不是「画出来的闭合矩形 + 标题栏文字」—— 标题栏矩形切分同样返回 0；
  · 图纸内容是 12 个**同名 INSERT 块（sdada）**，一个块 = 一整张图纸；
  · 于是旧链路退「视图聚类」，把柜体细节切成 8 个局部大样 —— 产品 0 个、图片全是放大块。

本模块就是补这一层：**同名、重复出现、尺寸像一张图纸的大 INSERT 块 = 一张图纸**。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
判定口径（全部相对全图尺寸，换个项目缩放不失灵）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  ① 候选：顶层 INSERT 且块名非空、不是匿名块（*U…）、不带 ATTRIB（那是明细行/标题栏块）；
     单块面积 ≥ 全图 1%、长宽比 0.3~3.5（挡条状表格与细长条）。
  ② 只认**同名重复 ≥2 次**的那一组（图纸模板才会被复制 N 份）；
     没有重复组时，唯一一个 ≥ 全图 5% 的大块也认（单张图纸包一个块）。
  ③ ★ 2026-11-09：同列合并已删除（原：横向重叠≥较窄者60%、纵向间距≤3倍图高 → 合并为同一产品）。
     现在每张图纸块单独成一个产品框，不再上下合并。
  ④ 产品名：在**每张图纸自己的顶部 25% 带**里找「像产品名的纯文字」
     （不含数字/冒号/括号、不在表头词表里），取最靠上的那条。
     上下两张图只要有一张带标题，整列就有名字（本图只有下排的图带标题）。

本模块只做纯计算，不读文件、不 import 项目其他模块 —— 解析链（ezdxf）和
图框快扫（纯组码）两边共用同一份口径，图框下标才对得上。

开关：环境变量 CAD_BOM_SHEET_FRAMES=0/off/false → 关闭（默认开）。
"""

import math
import os

# ── 阈值（相对全图包围盒，见模块头口径）──────────────────────────────────
MIN_AREA_FRAC = 0.01        # 单张图纸至少占全图面积 1%
SINGLE_AREA_FRAC = 0.05     # 只出现一次的块：至少占全图 5% 才当图纸
MIN_INSTANCES = 2           # 同名块至少重复 2 次
ASPECT_LO, ASPECT_HI = 0.3, 3.5
X_OVERLAP_RATIO = 0.6       # 同列合并：横向重叠 ≥ 较窄者 60%
MAX_ROW_GAP_RATIO = 3.0     # 同列合并：纵向间距 ≤ 3 倍图高
TOP_BAND_FRAC = 0.25        # 产品名只在图纸顶部 25% 带里找
MAX_TITLE_LEN = 14          # 产品名最长字数（再长是说明文字）
_DUP_IOU = 0.98             # 完全重合的两份 INSERT（重复插入）只留一个

_TRUE_OFF = {"0", "off", "false", "no", "close", "disable", "disabled"}

# 一定不是「产品名」的词：表头 / 做法 / 提示 / 部位名
_TITLE_STOP = (
    "门板", "造型", "颜色", "材质", "附件", "数量", "备注", "说明", "图号", "比例",
    "名称", "尺寸", "顶视", "底视", "正视", "侧视", "剖视", "大样", "节点", "平面",
    "立面", "剖面", "现场", "安装", "注意", "提示", "示意图", "文字", "表格", "序号",
    "高度", "宽度", "深度", "厚度", "见光", "封板", "收口", "踢脚", "拉手", "铰链",
    "抽屉", "背板", "层板", "立板", "台面", "五金", "板材", "工艺", "柜体", "柜内",
    "开放", "活动", "整体", "成品", "定制", "示意",
)

# 产品名里不可能出现的符号（表格串、尺寸串、键值串）
_TITLE_BAD_CHARS = "：:*()（）/\\|,，。；;、+="


def enabled():
    """开关：默认开；CAD_BOM_SHEET_FRAMES=0/off/false 关闭（出问题可一键回退旧链路）。"""
    v = os.environ.get("CAD_BOM_SHEET_FRAMES", "1")
    return str(v).strip().lower() not in _TRUE_OFF


def _box_area(b):
    return max(0.0, b["x1"] - b["x0"]) * max(0.0, b["y1"] - b["y0"])


def _union_box(boxes):
    return {"x0": min(b["x0"] for b in boxes), "y0": min(b["y0"] for b in boxes),
            "x1": max(b["x1"] for b in boxes), "y1": max(b["y1"] for b in boxes)}


def _extent_of(items):
    """全图包围盒（候选块自身的并集；调用方也可直接给 extent）。"""
    if not items:
        return None
    return _union_box(items)


def _iou(a, b):
    """两个框的交并比（判「同一位置的重复插入」）。"""
    ox = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
    oy = min(a["y1"], b["y1"]) - max(a["y0"], b["y0"])
    if ox <= 0 or oy <= 0:
        return 0.0
    inter = ox * oy
    ua = _box_area(a) + _box_area(b) - inter
    return inter / ua if ua > 0 else 0.0


def _dedupe(items):
    """同一块在同一位置插了两遍（内外双线）→ 只留面积大的那个。"""
    kept = []
    for it in sorted(items, key=lambda x: -_box_area(x)):
        if any(_iou(it, k) >= _DUP_IOU for k in kept):
            continue
        kept.append(it)
    return kept


def _is_sheet_shaped(b, extent_area):
    """尺寸像不像「一张图纸」：面积占比够 + 长宽比在窗口内。"""
    w, h = b["x1"] - b["x0"], b["y1"] - b["y0"]
    if w <= 0 or h <= 0 or extent_area <= 0:
        return False
    if _box_area(b) < MIN_AREA_FRAC * extent_area:
        return False
    hi, lo = (w, h) if w >= h else (h, w)
    ar = hi / lo if lo > 0 else 0.0
    return ASPECT_LO <= ar <= ASPECT_HI


def _same_column(a, b):
    """两张图纸是不是同一产品的上下两页：横向基本对齐 + 纵向不离谱。"""
    ox = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
    if ox <= 0:
        return False
    wmin = min(a["x1"] - a["x0"], b["x1"] - b["x0"])
    if wmin <= 0 or ox / wmin < X_OVERLAP_RATIO:
        return False
    if a["y1"] < b["y0"]:
        gap = b["y0"] - a["y1"]
    elif b["y1"] < a["y0"]:
        gap = a["y0"] - b["y1"]
    else:
        gap = 0.0
    hmin = min(a["y1"] - a["y0"], b["y1"] - b["y0"])
    return gap <= MAX_ROW_GAP_RATIO * hmin


def _merge_columns(sheets):
    """★ 2026-11-09：删除同列合并逻辑（横向重叠≥60%、纵向间距≤3倍图高 → 12块合6个）。
    每张图纸单独成一个产品框，不再上下合并。"""
    return [[s] for s in sheets]


def _keep_one_per_copy(group, texts):
    """同列内互为**副本**的图纸只留一份（2026-10-30 用户实报 WPDZ
    「生成图片没有过滤掉划线框区域的内容」→ 确认为：图里同一张图出现两遍，只保留一份）。

    10-29 口径假设同列上下两排是「同一产品的两张不同图」，但 WPDZ 实测拆穿：
    同列两份 INSERT 引用**同一个块定义**（12 个 sdada 同名块，一个块=一张图纸边框
    模板，产品内容散画在框内）——同块定义渲染内容必然相同，用户确认为同一张图
    复制了两遍。合并成一个产品框后 bbox 罩住两份内容+中间空白：
      ① 生成图同一张图出现两遍、中间大空白；
      ② AI 每个产品把同一张图读两遍 → 部件重复识别（明细行+ROW行双份）。

    判据（bbox 纯几何，不做像素比对）：同列中**块名相同**的两份即互为副本
    （DXF/DWG 块定义唯一，同名=同内容；「上下两页不同图」必然是不同块名，
    而本模块 _pick_block_group 本来就只取一个块名组——所以同名合并必是重复）。
    保留哪份：**优先留带产品名标题的那份**（标题是产品命名唯一证据，WPDZ 只有
    下排带标题）；都没有标题时留面积更大的（内容更全）。
    返回去重后的 group（不改变元素本身）。"""
    if len(group) <= 1:
        return group

    def _rank(sh):
        t = title_of((sh["x0"], sh["y0"], sh["x1"], sh["y1"]), texts)
        return (0 if t else 1, -_box_area(sh))

    kept = []
    for sh in sorted(group, key=_rank):
        if str(sh.get("name") or "") and any(
                str(sh.get("name") or "") == str(k.get("name") or "") for k in kept):
            continue                       # 同名副本：已留过一份，丢
        kept.append(sh)
    return kept


def _looks_like_title(s):
    """这串文字像不像「产品名」（纯中文/字母短词，不是表头、尺寸串、做法说明）。"""
    s = str(s or "").strip()
    if len(s) < 2 or len(s) > MAX_TITLE_LEN:
        return False
    if "\n" in s or "\r" in s:
        return False
    if any(ch.isdigit() for ch in s):
        return False
    if any(ch in _TITLE_BAD_CHARS for ch in s):
        return False
    if any(k in s for k in _TITLE_STOP):
        return False
    return any("\u4e00" <= ch <= "\u9fff" for ch in s)


def title_of(rect, texts):
    """在**一张图纸**的顶部带（TOP_BAND_FRAC）里找产品名；找不到返回 ""。

    rect —— (x0, y0, x1, y1) 单张图纸的包围盒（不要传合并后的列框：
            合并框的顶部是上排那张图，产品名通常写在下排那张图的顶部）。
    取最靠上的候选（同一高度取更短、更靠右的 —— 标题一般压在右上角）。
    """
    x0, y0, x1, y1 = rect
    h = y1 - y0
    if h <= 0:
        return ""
    top = y1 - TOP_BAND_FRAC * h
    best, best_key = "", None
    for t in texts or []:
        s = str(t.get("text") or t.get("content") or "").strip()
        p = t.get("pos") or [None, None]
        if not s or p[0] is None or p[1] is None:
            continue
        x, y = float(p[0]), float(p[1])
        if not (x0 - 2 <= x <= x1 + 2 and y0 - 2 <= y <= y1 + 2):
            continue
        if y < top:                                  # 不在顶部带（正文/表格区）
            continue
        if not _looks_like_title(s):
            continue
        key = (y, -len(s), x)
        if best_key is None or key > best_key:
            best_key, best = key, s
    return best


def _pick_block_group(items, extent_area):
    """挑出「图纸模板」那一组：同名重复 ≥2 次的总面积最大者；否则唯一大块。"""
    by_name = {}
    for it in items:
        by_name.setdefault(it["name"], []).append(it)
    best = None                                     # (total_area, name, sheets)
    for nm, lst in by_name.items():
        sheets = _dedupe(lst)
        if not sheets:
            continue
        if len(sheets) >= MIN_INSTANCES:
            total = sum(_box_area(b) for b in sheets)
        elif _box_area(sheets[0]) >= SINGLE_AREA_FRAC * extent_area:
            total = _box_area(sheets[0])
        else:
            continue
        if best is None or total > best[0]:
            best = (total, nm, sheets)
    return best


def _clean_items(items):
    """剔掉坐标缺失/非数的块（退化块、坏 DXF），后面的几何运算才能放心算。

    真实图纸里 INSERT 包围盒有可能是 None / ±inf（空块、被炸开的块），
    这类块本来也当不了「一张图纸」，直接不进候选即可。
    """
    out = []
    for it in items or []:
        if not isinstance(it, dict) or not it.get("name"):
            continue
        try:
            vals = [float(it[k]) for k in ("x0", "y0", "x1", "y1")]
        except Exception:                                    # noqa: BLE001
            continue
        if any(math.isinf(v) or math.isnan(v) for v in vals):
            continue
        if vals[2] <= vals[0] or vals[3] <= vals[1]:          # 反向/零面积框
            continue
        out.append(it)
    return out


def detect_sheet_frames(items, texts=None, extent=None):
    """大 INSERT 块 → 图框列表（与 detect_frames 同结构，另带 title/sheet_block）。

    items  —— [{"name": 块名, "x0","y0","x1","y1", "pos":[x,y]?}] 顶层 INSERT 的包围盒
    texts  —— [{"text": ..., "pos": [x, y]}] 顶层文字（取产品名用，可缺省）
    extent —— 全图包围盒 dict；不给就用 items 的并集

    返回 [] 表示「认不出来」—— 调用方保持旧行为（退视图聚类），绝不硬造框。
    """
    if not items:
        return []
    items = _clean_items(items)
    if not items:
        return []
    ext = extent or _extent_of(items)
    if not ext:
        return []
    try:
        extent_area = _box_area(ext)
    except Exception:                                        # noqa: BLE001
        return []
    if extent_area <= 0 or math.isinf(extent_area) or math.isnan(extent_area):
        return []
    cands = [it for it in items
             if it.get("name") and not str(it["name"]).startswith("*")
             and it.get("x0") is not None and _is_sheet_shaped(it, extent_area)]
    if not cands:
        return []
    picked = _pick_block_group(cands, extent_area)
    if not picked:
        return []
    _total, nm, sheets = picked
    frames = []
    for group in _merge_columns(sheets):
        # ★ 2026-10-30 同列副本去重：同块名两份=同一张图复制两遍，只留一份
        # （见 _keep_one_per_copy 注释；不同块名的同列合并口径不变）
        group = _keep_one_per_copy(group, texts)
        box = _union_box(group)
        title = ""
        for sh in group:                            # 每张图纸各自找标题（上排多数没标题）
            title = title_of((sh["x0"], sh["y0"], sh["x1"], sh["y1"]), texts)
            if title:
                break
        cx = (box["x0"] + box["x1"]) / 2.0
        cy = (box["y0"] + box["y1"]) / 2.0
        frames.append({"name": nm,
                       "x0": float(box["x0"]), "y0": float(box["y0"]),
                       "x1": float(box["x1"]), "y1": float(box["y1"]),
                       "pos": [cx, cy],
                       "sheet_block": True,
                       "sheet_count": len(group),
                       "title": title})
    frames.sort(key=lambda f: (f["x0"], f["y0"]))
    return frames
