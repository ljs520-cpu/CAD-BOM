# -*- coding: utf-8 -*-
"""图纸标注 → BOM 行「备注」的唯一口径。

背景（2026-11-20 用户实报）：
    图纸上的中文标注（如「背板同步位置开孔走线」「灯带长度480mm」
    「预埋2-M6*15内外牙，使用连接铁片连接下柜」）已经被识别出来，并落在
    `remark / spec_note` 里，但 BOM 确认页「备注」列读的是 `note`，而
    `cad_parse_parts` 没有 note 列、接口也没把 remark 带出来 → 页面永远空白。

本模块只做“哪段文字可以当这一行的备注”的纯函数判断，不依赖数据库 / 前端：
    ① 优先用人工 `note`（原样保留）；
    ② 其次用 `remark`（AI/明细表给的该行图面原文）；
    ③ 最后用 `spec_note`（规格来源证据，可能是标注原文）。
过滤掉通用占位串与整张图的变更说明，避免把「根据大货样品更改报告…」
这种全局长文贴到每一块板上。
"""
import re

_NOTE_MAX = 240

# 这些不是“这一块板”的标注，不能进备注列
_GENERIC = (
    "图纸未标注数量",
    "尺寸未关联",
    "分析材料·",
    "分析材料",
    "side panel",
    "top panel",
    "bottom panel",
    "shelves hide",
    "product",
    "unknown",
    "n/a",
    "块引用统计",
    "引用统计",
    "block:",
    "count:",
)

# 整图级变更记录：命中且较长 → 不能逐行复制
_GLOBAL_MARKERS = (
    "根据大货",
    "根据一线",
    "根据邮件",
    "更改报告",
    "修改记录",
    "技术要求",
    "NOTE :",
    "注：",
    "REV.",
    "版次",
)

_SYNONYMS = {
    "侧板": ("侧板", "旁板"),
    "背板": ("背板",),
    "顶板": ("顶板", "上盖"),
    "底板": ("底板",),
    "层板": ("层板", "活动层板", "搁板"),
    "门板": ("门板", "实木门"),
    "抽屉面板": ("抽面", "抽屉面板"),
    "滑轨": ("滑轨", "轨道"),
    "合页": ("合页", "铰链"),
    "拉手": ("拉手", "扣手"),
    "调节脚": ("调节脚",),
    "角木": ("角木",),
    "连接铁片": ("连接铁片", "铁片"),
    "膨胀螺丝": ("膨胀丝", "膨胀螺丝"),
    "黑色塑料盖": ("黑色塑料盖", "塑料盖"),
    "门吸": ("门吸",),
    "层板夹": ("层板夹",),
    "隔板托": ("隔板托",),
    "灯带": ("灯带",),
    "触摸开关": ("触摸开关", "开关"),
    "主材小木块": ("主材小木块", "小木块"),
    "下横条": ("下横条",),
    "岩板": ("岩板",),
    "堵孔件": ("堵孔件",),
    "圆木棒": ("圆木棒",),
    "铝框门拉手型材": ("铝框门拉手", "拉手型材"),
    "预埋件": ("预埋件", "预埋"),
}


def _row_tokens(row):
    """从行名提取用于匹配变更条目的中文词；太泛的“柜体/层板”降低优先级。"""
    name = _norm((row or {}).get("name")).replace(" ", "")
    if not name:
        return []
    toks = [name]
    # 去上/下柜、左右、前后等前缀，保留“侧板/背板/门板/层板”这类构件词
    short = re.sub(r"^(上柜|下柜|左|右|前|后|上|下|侧|内|外)+", "", name)
    if short and short not in toks:
        toks.append(short)
    for k, syns in _SYNONYMS.items():
        if k in name:
            toks.extend(syns)
    out = []
    for t in toks:
        if t and t not in out:
            out.append(t)
    return out


def _global_items(text):
    """「根据大货…更改：1.xxx 2.xxx」→ ['1.xxx', '2.xxx']。"""
    text = _norm(text)
    parts = re.split(r"(?=\d{1,2}[.、](?!\d))", text)
    items = [p.strip() for p in parts if p.strip()]
    return items or [text]


def _pick_global_item(text, row):
    """从整图变更记录里挑出和这一行最相关的一条；泛行（柜体）不抢注。"""
    toks = _row_tokens(row)
    if not toks:
        return ""
    # “柜体/柜身”是装配泛称，变更记录里十几条都含它，不能整段贴到一行上
    if len(toks) == 1 and toks[0] in ("柜体", "柜身", "产品"):
        return ""
    best, best_score = "", 0
    for it in _global_items(text):
        score = 0
        for t in toks:
            score += it.count(t) * (3 if len(t) >= 4 else 2)
        if score > best_score:
            best, best_score = it, score
    # 只返回真正命中的条目；没命中不猜
    return best if best_score else ""


def _norm(text):
    return re.sub(r"[\s\r\n\t]+", " ", str(text or "")).strip()


def _is_generic(text):
    low = text.lower()
    return any(g.lower() in low for g in _GENERIC)


def _is_global_long(text):
    # 「根据大货样品更改报告更改：1...19...」是整图变更记录，不能逐行贴；
    # 有的短版本只有 100 多字，所以除长度外还看「根据…更改」句式。
    if text.startswith("根据") and "更改" in text:
        return True
    return len(text) > 120 and any(m in text for m in _GLOBAL_MARKERS)


def annotation_note(row):
    """返回该行可显示的备注；没有则空串（绝不编造）。"""
    row = row or {}
    for key in ("note", "remark", "spec_note"):
        text = _norm(row.get(key))
        if not text:
            continue
        if key != "note":
            if _is_generic(text):
                continue
            if _is_global_long(text):
                # 整图变更记录不是不能利用：按行名从编号条目里挑对应的一条，
                # 例如「滑轨」→「2.所有滑轨统一改为300长…」。
                picked = _pick_global_item(text, row)
                if picked:
                    return picked[:_NOTE_MAX]
                continue
            # remark/spec_note 必须是图面中文标注；纯英文内部证据（side panel）不进备注
            if not re.search(r"[\u4e00-\u9fff]", text):
                continue
        return text[:_NOTE_MAX]
    return ""
