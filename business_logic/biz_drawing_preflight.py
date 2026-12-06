# -*- coding: utf-8 -*-
"""图纸前置检查（preflight）——解析之前，先说清楚「这份图纸缺什么」。

为什么要这个模块
----------------
以前的做法是：用户拖一个 DWG 进来 → 点「开始解析」→ 转圈半天 → 最后啥也没识别出，
或者识别出全 0 价。用户根本不知道是自己图纸的问题、缺转码器的问题、还是图层画错层的问题。

现在改成：**解析前先体检**，把「能不能解析成功」这件事变成可回答的问题。
返回三类结论：
  · blockers 硬伤 —— 不解决一定解析不了 / 解析结果不可用，直接拦住；
  · warnings 隐患 —— 能解析但大概率不准，先提示；
  · hints  建议 —— 不影响结果，但做了更好。

用法：
    from business_logic.biz_drawing_preflight import preflight
    rep = preflight(r"D:/图纸/001-1.dwg", unit="auto")
    if not rep["ok"]:
        print(rep["blockers"])

界面入口：Web 首页「🔍 图纸体检」按钮 → POST /api/preflight
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 business_logic/biz_drawing_preflight.py ---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import copy
import json
import math
import os
import re
import shutil
import threading

from common.cad_text_codec import decode_cad_text

# ★ 2026-11-26（用户口径「没有重新上传文件之前数据都是共用结果」）：
#   同一份文件内容（sha256）的体检结论直接复用，不再为了「再点一次体检」重读 DXF。
#   只缓存完整跑完的报告；键含 unit/mode/版本，文件内容一变（重新上传）自然 miss。
_PREFLIGHT_CACHE = {}
_PREFLIGHT_CACHE_LOCK = threading.Lock()
_PREFLIGHT_CACHE_MAX = 8
# ★ 2026-11-26：报告结构变了（quality 增加 identity 段）→ 版本 +1，
#   否则同一份文件继续命中旧报告，页面顶部「产品身份」还是空的。
_PREFLIGHT_CACHE_VER = "pf7"   # 2026-12-02：视图口径改为用户口径（侧立面→plan、平面图→side、切图→section）+ HATCH pattern 明细；pf6 报告的视图归类与填充类型都不可复用
# ★ 2026-11-27（用户实报「图纸体检还是很慢」）：
#   内存缓存进程一重启就丢，重启后第一次体检又要重转 DXF（1.4s）+ 重读 11MB DXF（4~6s）。
#   把完整报告落盘到 data/preflight_cache/，跨进程复用；键含内容 sha256 + unit + mode + 版本，
#   文件重传 / 换模式自然 miss。只落完整跑完的报告，异常态不落盘。
_PREFLIGHT_DISK_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "preflight_cache")


def _disk_path(key):
    sig, unit, mode, ver = key
    safe_unit = re.sub(r"[^0-9A-Za-z_.-]", "_", str(unit or "auto"))[:24]
    safe_mode = re.sub(r"[^0-9A-Za-z_.-]", "_", str(mode or "vlm"))[:16]
    return os.path.join(_PREFLIGHT_DISK_DIR, "%s_%s_%s_%s.json" %
                        (str(sig)[:16], safe_unit, safe_mode, ver))


def _disk_get(key):
    """读磁盘里的体检报告（没有/坏掉/未跑完都返回 None）。"""
    try:
        path = _disk_path(key)
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("ok") is not None else None
    except Exception:                                # noqa: BLE001
        return None


def _disk_put(key, rep):
    """写磁盘缓存（原子替换；失败不影响体检结果）。"""
    try:
        os.makedirs(_PREFLIGHT_DISK_DIR, exist_ok=True)
        path = _disk_path(key)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:                                # noqa: BLE001
        pass


def _file_sig(path):
    """内容指纹：复用出图链同一份分块 sha256，不把整份图纸读进内存。"""
    try:
        from frontend.biz_frame_render import _file_sha256
        return _file_sha256(path)
    except Exception:                                # noqa: BLE001
        return ""


def _cache_key(path, unit, mode):
    sig = _file_sig(path)
    if not sig:
        return None
    return (sig, str(unit or "auto"), str(mode or "vlm"), _PREFLIGHT_CACHE_VER)


def cached_preflight(path, unit="auto", mode="vlm"):
    """只查体检缓存：命中返回报告副本，未命中返回 None（供调用方决定要不要先读 doc）。"""
    key = _cache_key(path, unit, mode)
    if not key:
        return None
    with _PREFLIGHT_CACHE_LOCK:
        hit = _PREFLIGHT_CACHE.get(key)
    if hit is None:
        hit = _disk_get(key)
        if hit is not None:
            with _PREFLIGHT_CACHE_LOCK:
                _PREFLIGHT_CACHE[key] = copy.deepcopy(hit)
    if hit is None:
        return None
    rep = copy.deepcopy(hit)
    try:
        rep["path"] = path or ""
        rep["file"] = os.path.basename(path) if path else ""
        rep["ext"] = os.path.splitext(path)[1].lower() if path else ""
        rep["size_mb"] = _mb(path) if path and os.path.isfile(path) else rep.get("size_mb", 0)
    except Exception:                                # noqa: BLE001
        pass
    return rep


from business_logic import biz_preflight_components as components
from common.drawing_views import view_counts, view_hits, EXTRA_VIEWS

# ============================================================
# 常量：什么算支持、什么算辅助层
# ============================================================
MAX_MB = 50

# 可被解析的扩展名（本地几何模式支持这些）
EXT_GEOM = (".dxf", ".dwg", ".step", ".stp", ".stl", ".igs", ".iges")
EXT_PDF = (".pdf",)
EXT_ALL = EXT_PDF + EXT_GEOM

# 只收图片：只有像素，抽不出矢量 —— 属于硬伤
EXT_IMAGE = (".png", ".jpg", ".jpeg", ".bmp", ".webp")

# 辅助线图层关键字 —— 以 backend/cad_parser.py 为唯一数据源。
# 2026-10-09 改造：这里原先是手工拷贝的副本，与 CAD图层解析.AUX_LAYER_KW 互为影子。
# 任何一侧改动忘同步，就会出现「前置检查判定图层正常、解析阶段却被整层丢弃」
# 这种最难排查的分歧。改为动态引用单源；引用不到（模块缺失/单独分发/重库未装）
# 自动退回本地副本，保证离线也能跑。
def _load_aux_kw():
    import os as _os
    import importlib.util as _ilu
    # 七区归类后本文件位于 business_logic/，项目根 = 上两级目录
    here = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    src = _os.path.join(here, "backend", "cad_parser.py")
    fallback = ("defpoints", "辅助", "构造", "中心线", "center", "aux",
                "hatch", "hatches", "dim", "标注", "title", "图框", "border")
    if not _os.path.isfile(src):
        return fallback
    try:
        spec = _ilu.spec_from_file_location("_cad_layer_ssot", src)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return tuple(mod.AUX_LAYER_KW) or fallback
    except Exception:
        return fallback


AUX_LAYER_KW = _load_aux_kw()

# 明细栏关键字：VLM 模式靠它定位部件行
BOM_KW = ("明细", "明细栏", "明细表", "序号", "代号", "bom", "名称", "数量", "材料", "备注")

# 厚度线索：缺厚度时引擎会按 1mm 兜底，会算错
THK_PAT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:t|thk|厚)\b", re.I)
THK_PAT2 = re.compile(r"厚\s*度|THICKNESS", re.I)

# 尺寸标注线索：PDF 的 pt→mm 比例尺靠它校准
DIM_PAT = re.compile(
    r"(∅|Ø|φ|R\d|\d+(?:\.\d+)?\s*mm|\d+\s*[xX×]\s*\d+|"
    r"\d{2,5}\s*[Ww]\s*[*×xX]\s*\d{1,4}\s*[Dd]\s*[*×xX]\s*\d{1,4}\s*[Hh])", re.I)

# 图纸单位线索（含「数字紧挨单位」如 2700mm，避免漏判）
UNIT_PAT = re.compile(r"\b(mm|cm|m|毫米|厘米|米)\b|(?<=\d)(?:mm|cm|m)\b", re.I)

# —— 2026-10-26：语义理解补全度所需的关键词（决定模型能不能读懂这份图）——
# 材质词：图面声明了材质，模型才能填 material（否则材料费静默记 0，核心痛点）
MATERIAL_KW = ("材质", "冷轧", "热轧", "镀锌", "不锈钢", "铝", "铝合金", "实木", "多层",
               "颗粒", "密度板", "密度", "亚克力", "玻璃", "岩板", "钢板", "碳钢",
               "Q235", "304", "316", "饰面", "混油", "烤漆", "贴皮", "刨花", "OSB",
               "欧松", "木皮", "木板")


# 繁体标题栏/明细栏常见字 → 简体（只用于标签比对，不修改原文）
_T2S = str.maketrans({
    "圖": "图", "紙": "纸", "樣": "样", "稱": "称", "號": "号", "編": "编",
    "產": "产", "數": "数", "標": "标", "題": "题", "欄": "栏", "設": "设",
    "計": "计", "審": "审", "準": "准", "製": "制", "簽": "签", "處": "处",
    "註": "注", "備": "备", "規": "规", "單": "单", "張": "张", "餘": "余",
    "馮": "冯", "濤": "涛", "記": "记", "對": "对", "藝": "艺", "聯": "联",
    "鴻": "鸿", "視": "视", "體": "体", "總": "总", "細": "细", "說": "说",
    "書": "书", "顏": "颜", "膠": "胶", "闆": "板", "門": "门", "鉸": "铰",
    "鏈": "链", "絲": "丝", "釘": "钉", "銷": "销", "軸": "轴", "輪": "轮",
    "腳": "脚", "墊": "垫", "條": "条", "寬": "宽", "長": "长", "邊": "边",
    "線": "线", "臺": "台", "灣": "湾", "萬": "万", "個": "个", "週": "周",
    "價": "价", "幣": "币", "質": "质", "檢": "检", "驗": "验",
})

# ============================================================
# 2026-10-29：标题栏「字段值」判定 —— 修「图号明明空着，体检却说已具备」
# ============================================================
# 旧判据 `"图号" in text` 查的是**栏目名**，不是**值**。「图号：」这几个字是标题栏里
# 永远印着的固定标签，字段空不空都有 → 恒真。实证：无锡26040271混油门单
# （4 个门洞标题栏各印一次「图号：」，全图 0 个属性块、也找不到任何形如图号的编码串），
# 体检照样报「✅ 已具备」。反过来 A项目图纸-V5 的属性块 tag=图号 值=FHLBD13A24001，
# 才是真的具备。所以这里只认**值**，按三级证据（强→弱）取第一条命中：
#   ① 属性块：ATTRIB 的 tag 命中栏目名，且 value 非空（最权威，标题栏做成属性块时）
#   ② 同一条文字里「图号：X」——标签与值写在同一个实体里
#   ③ 标签右侧/邻近有一条像值的文字（纯文字标题栏：标签和值是两个独立 TEXT）
# 三级都没有 → 判「缺失」，并区分「有栏位没填值」和「图上根本没这个栏」。
FIELD_LABELS = {
    "图号": ("图号", "图样编号", "图纸编号", "文件编号", "图样代号", "产品代号",
             "dwgno", "drawingno", "partno"),
    "图名": ("图名", "图纸名称", "图样名称", "产品名称", "部件名称", "工程名称", "件名"),
}

# 只在「标题栏上下文」里才认的栏目名（属性块 tag 专用）。
# 「名称」在明细栏里是每一行的列头（部件名），单看 tag 会把某个螺丝的名字当成整张图
# 的产品名 → 又一种张冠李戴。要求**同一个属性块里同时有图号 tag** 才认：标题栏才是
# 一张图/一个部件的身份证（实证：A项目图纸-V5 坚朗标题栏 tag=名称 值=单板立柱，
# 与 tag=图号 值=FHLBD13A24001 成对出现）。
FIELD_LABELS_CTX = {"图名": ("名称",)}
# 判「这块是不是标题栏」用的锚点 tag（比对前按 _norm_label 归一化）
_TB_ANCHOR_TAGS = ("图号", "图样编号", "图纸编号", "文件编号", "图样代号")

# 邻近候选的「不像值」黑名单：命中任一词就认为它是另一个栏目名/表头，不是值
VALUE_STOP = ("图号", "图名", "标题栏", "设计", "审核", "批准", "比例", "日期", "备注",
              "数量", "序号", "材料", "材质", "名称", "规格", "表面处理", "工艺", "页",
              "签名", "重量", "机型", "客户", "项目", "地址", "电话", "单位", "版本",
              "阶段", "标记", "更改", "分区", "技术要求", "说明", "符号", "图框", "共",
              "第", "明细", "代号", "尺寸", "编号", "文件", "图形", "视图", "比例尺")

# 值最短长度：门单实测「图号：」后面紧邻的是剖切标记「A」这类单字符，不能当图号
# ★ 从规则配置读取，不再硬编码
def _get_title_min_len():
    from business_logic.bom_rules import get_rules as _get_rules
    _rules = _get_rules("cad_geom_rules") or {}
    return int(_rules.get("title_value_min_len", 2))

# 「看着像值但其实不是这个栏的答案」的形状黑名单（2026-10-29）
_DATE_PAT = re.compile(r"^\d{2,4}\s*[.\-/年]\s*\d{1,2}\s*[.\-/月]\s*\d{1,2}\s*日?$")
_RATIO_PAT = re.compile(r"^\d+(?:\.\d+)?\s*[:：/]\s*\d+(?:\.\d+)?$")      # 1:8、2/5
_DIM_PAT = re.compile(r"^\d+(?:[.\d]*)\s*(mm|cm|m|千克|kg|个|件|支)?$", re.I)


def _value_fits(field, s):
    """值形状是否配得上这个栏目。

    光判「非空」还不够：实测 26款大配饰屋 的体检把邻近的「2026.10.07」（日期）
    当成了图纸名称 —— 那就是另一种假阳性（有值，但值是错栏位的）。
      · 日期、比例、页码、纯数字尺寸都不配当图号/图名；
      · 图名必须含汉字或字母（一串数字一定是日期/序号/规格，不是名字）；
      · 图号必须含数字（纯汉字那是一句说明，不是编码）。
    """
    t = str(s or "").strip()
    if not t:
        return False
    if _DATE_PAT.match(t) or _RATIO_PAT.match(t):
        return False
    if _DIM_PAT.match(t):                                  # 纯数字（可带单位）
        return False
    has_alpha = bool(re.search(r"[A-Za-z\u4e00-\u9fff]", t))
    has_digit = bool(re.search(r"\d", t))
    if field == "图名":
        return has_alpha
    if field == "图号":
        return has_alpha and has_digit
    return True


def _label_value_ok(field, s):
    """两级把关：先排除「根本不是值」（空串/符号/控制码/别的栏目名），
    再排除「是值但不配当这个栏的答案」（日期、比例、纯数字串）。"""
    return _looks_like_value(s) and _value_fits(field, s)


def _norm_label(s):
    r"""栏目名比对用归一化：去空白（CAD 里常写成「图    号」）、去全半角冒号、转小写。
    台湾图纸的标题栏/明细栏常是繁体，且 AutoCAD 会把中文写成 Unicode 转义；
    调用方先 decode_cad_text，这里再把常见繁体字折成简体，避免「名稱」≠「名称」。"""
    t = re.sub(r"\s+", "", str(s or ""))
    t = t.replace("：", "").replace(":", "").lower()
    return t.translate(_T2S)


def _looks_like_value(s):
    """这条文字像不像「值」而不是另一个栏目名/控制码残渣。"""
    t = re.sub(r"\s+", " ", str(s or "")).strip()
    if len(t) < _get_title_min_len():
        return False
    if not t.strip("·—-*/\\;.,、。（）()[]「」<>《》 \t"):     # 全是符号 → 不是值
        return False
    if t.startswith("{\\") or "\\f" in t.lower() or "\\c" in t.lower():
        return False                                        # MTEXT 控制码残渣，读不准就不认
    n = _norm_label(t)
    return not any(_norm_label(stop) in n for stop in VALUE_STOP)


def _label_hit(text):
    """这段文字里出现的栏目名（返回字段名，命中的第一个）。"""
    n = _norm_label(text)
    if not n:
        return ""
    for field, labels in FIELD_LABELS.items():
        for lb in labels:
            if lb in n:
                return field
    return ""


def _split_label_values(text, with_rank=False):
    """把一条文字按栏目名切成 [(field, 候选值)]，可一条文字里含好几栏。

    为什么要切边界：标题栏常见「图号：A0-001 图名：混油门单 比例 1:10」写成一整条，
    只截「标签之后」会把后面几栏一起吞进来（2026-10-29 实测：图名的候选值变成
    「混油门单 比例 1:10 审核 设计」）。所以：
      · 右边界 = 下一个栏目名出现的位置；
      · 候选值 = 边界内**第一个空白分隔的 token**（标题栏一栏的值就是一个短码或一个名字）。

    with_rank=True 时多带一个「这个栏名在该字段标签表里的次序」（见 _label_rank），
    供调用方在一堆同类栏位里挑最贴切的那一个（产品名称 赢过 工程名称）。
    """
    raw = str(text or "")
    if not raw.strip():
        return []
    sq, idx_map = [], []                       # sq = raw 去空白后的串；idx_map[i] = 对应原文下标
    for i, ch in enumerate(raw):
        if not ch.isspace():
            sq.append(ch)
            idx_map.append(i)
    sqn = "".join(sq).lower()
    if not sqn:
        return []
    hits = []                                  # [(pos, len, field, 标签次序)]
    taken = [False] * len(sqn)
    for field, labels in FIELD_LABELS.items():
        for rank, lb in enumerate(labels):
            start = 0
            while True:
                pos = sqn.find(lb, start)
                if pos < 0:
                    break
                seg = slice(pos, pos + len(lb))
                if not any(taken[seg]):                        # 不与已认定的标签重叠
                    for k in range(pos, pos + len(lb)):
                        taken[k] = True
                    hits.append((pos, len(lb), field, rank))
                start = pos + 1
    hits.sort(key=lambda x: (x[0], -x[1]))
    out = []
    for n, (pos, ln, field, rank) in enumerate(hits):
        nxt = hits[n + 1][0] if n + 1 < len(hits) else len(sqn)
        if nxt <= pos + ln:
            val = ""
        else:
            cut = idx_map[pos + ln]
            end = idx_map[nxt - 1] + 1 if nxt - 1 < len(idx_map) else len(raw)
            tail = re.sub(r"^\s*[：:\-—/、,，\.。]?\s*", "", raw[cut:end], count=1).strip()
            toks = tail.split()
            val = toks[0] if toks else ""
        out.append((field, val, rank) if with_rank else (field, val))
    return out


def _label_rank(field, txt):
    """栏目名在本字段标签表里的次序（越小越像正品栏名）；没命中返回 99。

    标题栏里「工程名称」也含“名称”、也算得上图名一类，但它填的是楼盘名不是产品名。
    同一份图上多个栏位都能匹配时按这个次序挑最贴切的那一个（2026-10-29 实测门单：
    「产品名称：二层主卧单开门」应优先于「工程名称：建发青江悦府2-2-102」）。
    """
    n = _norm_label(txt)
    if not n:
        return 99
    for i, lb in enumerate(FIELD_LABELS.get(field, ())):
        if lb in n:
            return i
    return 99


def _near_value(recs, lab_x, lab_y, lab_h, exclude_idx, field=""):
    """③ 邻近取值：标签与值分属两条文字时，按标题栏的两种排版找。

    recs 已是模型空间坐标（virtual_entities 自带插入点/缩放变换），可直接比距离。
    窗口都按**字高**折算，所以与图纸实际单位无关：
      · 横排「图号： A0-001」——值在标签右侧同一行；
      · 竖排「产品名称：」/「二层主卧单开门」——标签在上、值在正下方（图森这类
        标题栏很常见，2026-10-29 实测门单就是这么写的）。
    窗口尺度（2026-10-29 两次收紧）：原先横向允许 45 个字高，一整张标题栏都落在窗口里，
    邻栏的日期、比例会被当成值；改成右 8 字高 / 下 7 字高，并要求值形状配得上该栏目。

    返回 (值, 距离/字高, 版式)，没找到 → ("", 0, "")。这一级终究是**按位置猜**，
    命中什么算「偏弱」不算「已具备」，由调用方定级。
    """
    h = lab_h if lab_h and lab_h > 0 else 3.5
    best, best_d, best_kind = "", None, ""
    for i, (txt, x, y, hh) in enumerate(recs):
        if i == exclude_idx:
            continue
        dx, dy = x - lab_x, y - lab_y
        right = (-1.0 * h <= dx <= 8.0 * h) and abs(dy) <= 1.5 * h
        below = abs(dx) <= 3.0 * h and (-7.0 * h <= dy <= -0.5 * h)
        if not (right or below):
            continue
        if _label_hit(txt):                    # 另一个栏目名，不是值
            continue
        if not _looks_like_value(txt):
            continue
        if field and not _value_fits(field, txt):
            continue                            # 日期/比例/纯数字串不配当图号图名
        kind = "右侧" if right else "下方"
        d = (dx if right else -dy) / h          # 同类里取最贴着的
        if best_d is None or d < best_d:
            best, best_d, best_kind = txt.strip(), d, kind
    return best, (best_d or 0.0), best_kind


_TITLE_CTX_LABELS = ("图号", "图样编号", "图纸编号", "比例", "材质", "材料",
                     "工艺", "批准", "审核", "设计", "日期")
_TABLE_CTX_LABELS = ("序号", "数量", "单位", "规格", "备注", "明细", "编码")


def _title_context_count(recs, x, y, h):
    """「名称」要能证明自己处在标题栏，而不是明细表列头。

    标题栏通常把「名称」与图号/比例/材质/工艺/批准/审核排在同一组网格里；
    明细表的「名称」列头附近则是序号/数量/单位/规格/备注。这里按标签周围
    30 个字高统计两类锚点：标题栏锚点至少 2 类，且明细栏锚点不能到 2 类。
    """
    radius = 30.0 * (h if h and h > 0 else 3.5)
    title_hits, table_hits = set(), set()
    for txt, rx, ry, _h in recs:
        if abs(rx - x) <= radius and abs(ry - y) <= radius:
            n = _norm_label(txt)
            for lb in _TITLE_CTX_LABELS:
                if lb in n:
                    title_hits.add(lb)
            for lb in _TABLE_CTX_LABELS:
                if lb in n:
                    table_hits.add(lb)
    return len(title_hits), len(table_hits)


def _probe_name_title(recs):
    """纯文字标题栏的「名称」栏：标签是独立 TEXT，值在右侧/下方。

    用户实报（2026-11-25）：标题栏写的是「名称」而不是「图名」，旧逻辑只认
    FIELD_LABELS 的图名/图纸名称等，于是误报「图上找不到图名栏位」。
    这里只在「名称」周围同时出现 ≥2 个标题栏锚点时才认，避免把明细栏的
    「名称」列头当成整张图的图名。
    """
    seen = False
    best = None
    for i, (txt, x, y, h) in enumerate(recs):
        if _norm_label(txt) != "名称":
            continue
        _th, _bh = _title_context_count(recs, x, y, h)
        if _th < 2 or _bh >= 2:
            continue
        seen = True
        hh = h if h and h > 0 else 3.5
        # 标题栏的「名称」列通常比图号列宽，不能用 _near_value 的 8 字高窗口。
        # 这里只在本标题栏网格内扫：右 30 字高、下 14 字高，仍排除别的栏目名。
        for j, (txt2, x2, y2, _h2) in enumerate(recs):
            if j == i or _label_hit(txt2):
                continue
            if not _label_value_ok("图名", txt2):
                continue
            dx, dy = x2 - x, y2 - y
            right = (0.0 <= dx <= 30.0 * hh) and abs(dy) <= 1.0 * hh
            below = abs(dx) <= 8.0 * hh and (-6.0 * hh <= dy <= -1.0 * hh)
            if not (right or below):
                continue
            d = (dx if right else -dy) / hh
            via = "标题栏「名称」栏%s" % ("右侧" if right else "下方")
            # 横排标题栏优先右侧：下方往往紧挨着下一行「批准/审核」的值，
            # 纯按距离会让「家具制图教学」这种签名抢走图名（test002 2026-11-25 实测）。
            key = (0 if right else 1, d, -len(txt2))
            if best is None or key < best[0]:
                best = (key, txt2.strip(), via)
    if best:
        return best[1], best[2], seen
    return "", "", seen


def _probe_title_mark(recs):
    """台湾/繁体标题栏的「圖樣標記」栏。

    这类标题栏把产品名/图号放在「圖樣標記」上方（不是常见的右侧/下方），
    BTT1174 实测：TT床 在标签上方 3.8 个字高，BTT1174 在同一标题栏右侧。
    只在「图样标记」标签里挑字高最大的那一组（主标题栏），并且排除
    视图名/明细表名（*平面图、*立体图、物料总表），避免把 25 个视图标题
    里的某一个当成产品名。
    """
    seen, best_name = False, None
    for i, (txt, x, y, h) in enumerate(recs):
        if _norm_label(txt) != "图样标记":
            continue
        seen = True
        hh = h if h and h > 0 else 3.5
        for j, (txt2, x2, y2, h2) in enumerate(recs):
            if i == j or _label_hit(txt2) or not _label_value_ok("图名", txt2):
                continue
            n2 = _norm_label(txt2)
            if any(k in n2 for k in ("图", "表", "明细", "物料", "总", "规格")):
                continue
            dx, dy = x2 - x, y2 - y
            above = abs(dx) <= 8.0 * hh and 0.5 * hh <= dy <= 6.0 * hh
            if not above:
                continue
            key = (-(h2 if h2 and h2 > 0 else 3.5), abs(dx), -len(txt2))
            if best_name is None or key < best_name[0]:
                best_name = (key, txt2.strip(), "标题栏「图样标记」上方", i)
    best_code = None
    if best_name is not None:
        # 图号只从**选中的主标题栏**里取，不能拿别处物料总表的 BTT1174-A1
        i = best_name[3]
        _txt, x, y, h = recs[i]
        hh = h if h and h > 0 else 3.5
        for j, (txt2, x2, y2, h2) in enumerate(recs):
            if i == j or _label_hit(txt2) or not _label_value_ok("图号", txt2):
                continue
            dx, dy = x2 - x, y2 - y
            if not (abs(dx) <= 30.0 * hh and -1.0 * hh <= dy <= 6.0 * hh):
                continue
            key = (abs(dx), -(h2 if h2 and h2 > 0 else 3.5), -len(txt2))
            if best_code is None or key < best_code[0]:
                best_code = (key, txt2.strip())
    if best_name:
        return (best_name[1], best_name[2],
                best_code[1] if best_code else "", seen)
    return "", "", "", seen


def _probe_fields(recs, pairs):
    """三级证据探测标题栏字段值。

    recs  = [(文字, x, y, 字高)]（模型空间坐标）
    pairs = [(属性 tag, 属性 value)] 或 [(tag, value, 同块 tag 集合)]
    返回 (fields, labels_seen)：
      fields[field]      = {"value":..., "via":...}   —— 只放真读到值的
      labels_seen[field] = True                        —— 栏目名出现过（但可能没填值）

    同类栏位并存时按「栏名次序 → 是否同一图框 → 距离」挑：
      · 栏名次序见 _label_rank（产品名称 赢过 工程名称）；
      · 同一图框见下面 ref（多帧图册里图号、图名要来自同一张图框）。
    """
    fields, labels_seen = {}, {}
    anchors = tuple(_norm_label(a) for a in _TB_ANCHOR_TAGS)
    # 多帧图纸（图册/门单：一张 DXF 里 N 个图框各有各的标题栏）：
    # 图号、图名应当来自**同一个图框**，否则报告里两个值来自不同产品，也是一种张冠李戴。
    # 第一个定下值的字段记下它标签的坐标，后面的字段在同样贴切的候选里优先挑离它最近的那一栏。
    ref = [None]                               # (x, y) 或 None

    def _far(x, y):
        """候选标签到参照图框的距离；没有参照时恒 0（不参与比较）。"""
        if ref[0] is None or x is None:
            return 0.0
        return ((x - ref[0][0]) ** 2 + (y - ref[0][1]) ** 2) ** 0.5

    for field, labels in FIELD_LABELS.items():
        # ① 属性块 tag → value（最强证据）。同名 tag 多块出现时按 _label_rank 挑最贴切那栏。
        best1 = None                           # ((次序, -值长), 值, tag)
        for p in pairs:
            tag, val = (str(p[0] or ""), p[1]) if len(p) > 1 else (str(p[0] or ""), "")
            sib = p[2] if len(p) > 2 else None
            n = _norm_label(tag)
            if not n:
                continue
            hit = any(lb in n for lb in labels)
            if not hit:
                # 上下文限定 tag（如明细栏里的「名称」）：只有同块带图号锚点、
                # 也就是这块确实是标题栏时，才允许当这个字段的证据。
                for lb in FIELD_LABELS_CTX.get(field, ()):
                    if lb in n and sib and any(a in sib for a in anchors):
                        hit = True
                        break
            if not hit:
                continue
            v = str(val or "").strip()
            # 属性块 tag 命中即认定「这栏存在」，但值还得配得上（空串、日期、
            # 纯数字串都算「没填对」）——否则会把 tag=图号 value=2026.10.07 当成有图号。
            labels_seen[field] = True
            if not _label_value_ok(field, v):
                continue
            key = (_label_rank(field, tag), -len(v))
            if best1 is None or key < best1[0]:
                best1 = (key, v, tag)
        if best1:
            fields[field] = {"value": best1[1],
                             "via": "属性块「%s」" % (best1[2] or "").strip()}
            continue
        # ② 同一条文字里「图号：X」（一条文字可能连着写好几栏，逐栏切）。
        #   多条文字都能匹配同一栏时先按栏名次序（产品名称 赢过 工程名称），
        #   次序相同再挑离参照图框最近的那一条（多帧图纸取同一帧的值）。
        best2 = None                           # ((次序, 距参照, -值长), 值, (x, y))
        for txt, x, y, _h in recs:
            for f2, v2, rank in _split_label_values(txt, with_rank=True):
                labels_seen[f2] = True
                if f2 != field or not _label_value_ok(field, v2):
                    continue
                v = str(v2).strip(" ：:--/、,，.。")
                key = (rank, _far(x, y), -len(v))
                if best2 is None or key < best2[0]:
                    best2 = (key, v, (x, y))
        if best2:
            fields[field] = {"value": best2[1], "via": "标题栏同一栏文字"}
            if ref[0] is None:
                ref[0] = best2[2]
            continue
        # ③ 标签是独立一条，值在它邻近（右同一行 / 正下方）的另一条文字里
        best3 = None                           # ((次序, 相对距离, 距参照), 值, 版式, (x, y))
        for i, (txt, x, y, hh) in enumerate(recs):
            ranks = [r for f, _v, r in _split_label_values(txt, with_rank=True)
                     if f == field]
            if not ranks:
                continue
            labels_seen[field] = True
            v3, d3, kind3 = _near_value(recs, x, y, hh, i, field)
            if not v3:
                continue
            key = (min(ranks), _far(x, y), d3)
            if best3 is None or key < best3[0]:
                best3 = (key, v3, kind3, (x, y))
        if best3:
            fields[field] = {"value": best3[1],
                             "via": "标签%s邻近文字" % (best3[2] or "右侧")}
            if ref[0] is None:
                ref[0] = best3[3]
    # ★ 2026-11-25：纯文字标题栏常用「名称」而不是「图名」。这一栏只在标题栏
    #   上下文（同网格有图号/比例/材质/工艺/批准/审核）里认，避免明细栏「名称」
    #   列头被误当成整张图的名称。
    # ★ 2026-12-01：台湾 BTT1174 图纸用「圖樣標記」+上方产品名，先走这条；
    #   它比「名称」更可靠，避免 25 个视图/明细栏的「名稱」抢走产品名。
    if "图名" not in fields:
        _mv, _mvia, _mcode, _mseen = _probe_title_mark(recs)
        if _mseen:
            labels_seen["图名"] = True
        if _mv:
            fields["图名"] = {"value": _mv, "via": _mvia}
        if _mcode and "图号" not in fields:
            fields["图号"] = {"value": _mcode, "via": "标题栏「图样标记」同栏"}
            labels_seen["图号"] = True
    if "图名" not in fields:
        _nv, _nvia, _nseen = _probe_name_title(recs)
        if _nseen:
            labels_seen["图名"] = True
        if _nv:
            fields["图名"] = {"value": _nv, "via": _nvia}
    return fields, labels_seen


def _name_title_from_lines(lines):
    """PDF/OCR 行文本里的「名称」栏：只在标题栏上下文中认。"""
    ctx = 0
    table = 0
    for ln in lines:
        n = _norm_label(ln)
        if any(lb in n for lb in ("图号", "比例", "材质", "材料", "工艺", "批准", "审核", "日期")):
            ctx += 1
        if any(lb in n for lb in _TABLE_CTX_LABELS):
            table += 1
    if ctx < 2 or table >= 2:
        return "", False
    for ln in lines:
        m = re.match(r"^名称\s*(?:[：:]\s*)?(.+)$", str(ln or "").strip())
        if not m:
            continue
        toks = m.group(1).strip().split()
        for tok in toks:
            if _label_value_ok("图名", tok):
                return tok, True
    return "", True


def _fields_from_lines(lines):
    """PDF/纯文本没有图元坐标：按行做「标签→值」切分（见 _split_label_values）。

    同类栏位并存时（工程名称 / 产品名称）也按栏名次序挑最贴切的那一栏，
    与 _probe_fields 的 ①②③ 保持同一口径，免得 PDF 走这条捷径又张冠李戴。
    """
    lines = [str(ln or "") for ln in lines]
    fields, labels_seen = {}, {}
    best = {}                                  # field → ((次序, -值长), 值)
    for ln in lines:
        for f, val, rank in _split_label_values(ln, with_rank=True):
            labels_seen[f] = True
            v = str(val or "").strip(" ：:--/、,，.。")
            if not _label_value_ok(f, v):
                continue
            key = (rank, -len(v))
            if f not in best or key < best[f][0]:
                best[f] = (key, v)
    nv = ""
    if "图名" not in best:
        nv, nseen = _name_title_from_lines(lines)
        if nseen:
            labels_seen["图名"] = True
        if nv:
            best["图名"] = ((0, -len(nv)), nv)
    for f, (_key, v) in best.items():
        via = "标题栏「名称」栏" if (f == "图名" and nv) else "标题栏同一行文字"
        fields[f] = {"value": v, "via": via}
    return fields, labels_seen


# 构件名特征词：部件旁有没有名称标注（越具体越好，避免只用「板/门/柜」这类泛词）
# 2026-10-28 补：五金/结构件高频名（夹板/立柱/螺钉/螺母…）——实测 A项目图纸-V5
# 构件全是「前夹板/后夹板/连接板/立柱板/M6对拧螺钉/M8盖型螺母」，旧表一个都不认 → 误报缺失。
COMP_KW = ("门板", "层板", "顶板", "底板", "侧板", "背板", "门框", "套板", "梃", "抽屉",
           "铰链", "拉手", "封边", "芯板", "面板", "腿", "床头", "座", "靠背", "橱", "衣柜",
           "夹板", "连接板", "立柱", "盖板", "护板", "垫片", "垫圈", "螺钉", "螺母", "螺栓",
           "圆棒", "方管", "圆管", "角码", "挂件", "堵头", "饰面")

# 下面进入几何/文字信号扫描


def _collect_dxf_signals(ents):
    """从 DXF 实体里抽取文字与关键图元标记（供语义补全度体检）。

    返回 (text, flags)：text 是所有 TEXT/MTEXT/ATTRIB 的拼接；
    flags 含 dim(尺寸标注) / block(块引用) / attrib(属性块) / closed(封闭轮廓)，
    以及 2026-10-29 新增的 **fields / labels_seen** —— 标题栏每个栏目「有没有取到值」
    与「栏目名出现过」（后者用来区分「栏位空着」和「图上根本没这栏」）。
    仅在 preflight 里做轻量扫描，不进入正式解析链路。

    ★ 2026-10-28 修复「明明有明细栏却报缺失」：原实现只扫 modelspace 顶层实体，
    而标题栏/明细栏几乎都是块（实测 A项目图纸-V5：顶层 474 条文字查不到
    「序号/数量/名称/材料」，块内递归展开后 1589 条全部命中 —— 坚朗标题栏/坚朗图框块）。
    现在递归展开 INSERT（virtual_entities + attribs，含嵌套块，深度上限 8），
    并按「块定义」缓存——同名块引用 N 次只展开一次，文字不重复拼接。
    ★ 2026-10-29 另加一遍**逐次插入**的几何采集（_walk_geo）：判断「图号有没有值」
    必须知道标签与值的位置关系，而同一标题栏每次插入的值各不相同，不能按块名去重。
    """
    parts, flags = [], {"dim": False, "block": False, "attrib": False, "closed": False}
    recs = []                                 # [(文字, x, y, 字高)] —— 模型空间坐标
    pairs = []                                # [(属性 tag, 属性 value, 同块 tag 集合)]
    _RECS_CAP = 20000                         # 超大图兜底：标题栏探测用不到几万条，别把内存吃穿
    try:
        _doc = ents[0].doc if ents else None   # 块定义查询用（_blk_has_text）
    except Exception:                                          # noqa: BLE001
        _doc = None

    def _txt(e):
        try:
            t = e.dxftype()
            if t == "TEXT":
                return decode_cad_text(e.dxf.text or "")
            if t == "MTEXT":
                # plain_text() 会剥掉 \fSimSun、\Q、\P 等控制码，拿到可读文字；
                # 老写法取 .text 会把 "{\\fSimSun|b0|i0|c134|p2;图号：}" 整串当文字
                try:
                    return decode_cad_text(e.plain_text() or "")
                except Exception:                                  # noqa: BLE001
                    return decode_cad_text(getattr(e, "text", "") or "")
            if t == "ATTRIB":
                return decode_cad_text(getattr(e, "text", "") or "")
        except Exception:                                          # noqa: BLE001
            pass
        return ""

    def _pt(e):
        """实体插入点 + 字高；坐标非法（NaN/inf）或取不到 → None（不参与邻近取值）。

        ★ 2026-10-29：MTEXT **没有** height 属性（ezdxf 会直接抛 DXFAttributeError），
        字高在 char_height 上。原先只取 height → MTEXT 一律拿到 0 → 邻近取值的窗口
        退化成 3.5 的兜底字高，而真图纸的字高是 50~60（实测这张门单），
        窗口小十几倍 → 「产品名称：」下面正对着的「二层主卧单开门」根本扫不到。
        """
        try:
            ip = e.dxf.insert
            x, y = float(ip[0]), float(ip[1])
            if not (math.isfinite(x) and math.isfinite(y)):
                return None
            h = 0.0
            for key in ("height", "char_height"):        # TEXT/ATTRIB 用 height，MTEXT 用 char_height
                try:
                    h = float(e.dxf.get(key, 0) or 0)
                except Exception:                          # noqa: BLE001
                    h = 0.0
                if h > 0:
                    break
            if not (h > 0 and math.isfinite(h)):
                h = 0.0
            return x, y, h
        except Exception:                                  # noqa: BLE001
            return None

    def _note(e, txt, sib=None):
        """把一条文字登记进几何证据（recs）与属性证据（pairs）。不改 parts，文字拼接照旧。

        sib = 该属性所属块里出现过的全部 tag（归一化集合），用于判断
        「tag=名称 这一条到底是标题栏的产品名，还是明细栏某一行的部件名」。
        """
        t = (txt or "").replace("\\P", "\n").strip()
        if not t:
            return
        try:
            if e.dxftype() == "ATTRIB":
                tag = (e.dxf.tag or "").strip()
                if tag:
                    pairs.append((tag, t, sib or frozenset()))
        except Exception:                                          # noqa: BLE001
            pass
        if len(recs) >= _RECS_CAP or len(t) > 120:     # 值都是短文本，长文说明/技术要求不参与
            return
        p = _pt(e)
        if p:
            recs.append((t, p[0], p[1], p[2]))

    blk_texts = {}          # 块名 -> 该块定义内的文字列表（同名块只展开一次）
    blk_appended = set()    # 已拼入 parts 的块名（引用 N 次只拼一次，文字不重复）
    _stack = set()          # 展开中的块名（防自引用循环块死循环）
    _no_text = {}           # 块名 -> 这棵块树里到底有没有文字（缓存，见 _blk_has_text）

    def _blk_has_text(name, depth=0):
        """virtual_entities() 是 deepcopy，大图上逐次插入展开非常慢
        （实测 A项目图纸-V5：1.8 万次调用 ≈ 15s）。绝大多数 INSERT 是几何块，
        里面一个字都没有，收了也用不上 —— 先按块定义（含嵌套，带缓存）判断
        有没有文字实体，没有就整块跳过。"""
        if not name or depth > 8:
            return False
        cached = _no_text.get(name)
        if cached is not None:
            return cached
        _no_text[name] = False                   # 先占位，防 A引B、B引A 递归死循环
        ok = False
        try:
            blk = _doc.blocks.get(name) if _doc is not None else None
            for e in (blk or []):
                t = e.dxftype()
                if t in ("TEXT", "MTEXT", "ATTRIB", "ATTDEF"):
                    ok = True
                    break
                if t == "INSERT" and _blk_has_text(e.dxf.name or "", depth + 1):
                    ok = True
                    break
        except Exception:                                          # noqa: BLE001
            ok = True                                            # 判不准就别冒险，照常展开
        _no_text[name] = ok
        return ok

    def _walk_geo(ins, depth):
        """逐次插入收坐标与属性值：virtual_entities 已把块内实体变换到模型空间，
        同一个标题栏插 4 次，每次的「图号」值可能不同，必须按插入实例分别看。"""
        if depth > 8 or len(recs) >= _RECS_CAP:
            return
        try:
            _nm = ins.dxf.name or ""
        except Exception:                                          # noqa: BLE001
            _nm = ""
        if not _blk_has_text(_nm):
            try:
                if next(ins.attribs, None) is None:
                    return                     # 块里没字、这次插入也没属性 → 整块跳过
            except Exception:                                      # noqa: BLE001
                return
        sib = set()                       # 本块内出现过的属性 tag —— 判「是不是标题栏」用
        try:
            for a in ins.attribs:
                _an = _norm_label(a.dxf.tag or "")
                if _an:
                    sib.add(_an)
        except Exception:                                          # noqa: BLE001
            pass
        _sib = frozenset(sib)
        try:
            for a in ins.attribs:
                _note(a, a.dxf.text or "", _sib)
        except Exception:                                          # noqa: BLE001
            pass
        try:
            for v in ins.virtual_entities():
                vt = v.dxftype()
                if vt in ("TEXT", "MTEXT", "ATTRIB"):
                    _note(v, _txt(v), _sib)
                elif vt == "INSERT":
                    _walk_geo(v, depth + 1)
        except Exception:                                          # noqa: BLE001
            pass

    def _walk_block(ins, depth):
        name = ""
        try:
            name = ins.dxf.name or ""
        except Exception:                                          # noqa: BLE001
            pass
        if not name or depth > 8:
            return []
        if name in blk_texts:
            return blk_texts[name]
        if name in _stack:                                 # A引B、B引A 的病态循环 → 断
            return []
        _stack.add(name)
        out = []
        try:
            for a in ins.attribs:                          # INSERT 的属性文字
                t = (a.dxf.text or "").strip()
                if t:
                    out.append(t)
        except Exception:                                  # noqa: BLE001
            pass
        try:
            # 直接读块定义，不用 virtual_entities()：这里只要**文字内容**，
            # 不需要模型空间坐标（坐标由 _walk_geo 那条路负责），
            # 而 virtual_entities 是 deepcopy，大图上白付十几秒（2026-10-29 实测）。
            blk = _doc.blocks.get(name) if _doc is not None else None
            for v in (blk or []):
                vt = v.dxftype()
                if vt in ("TEXT", "MTEXT", "ATTRIB"):
                    t = _txt(v).strip()
                    if t:
                        out.append(t)
                elif vt == "INSERT":
                    out.extend(_walk_block(v, depth + 1))
        except Exception:                                  # noqa: BLE001
            pass                                           # 个别怪异块展开失败 → 丢弃该块，不阻断
        _stack.discard(name)
        blk_texts[name] = out
        return out

    for e in ents:
        t = e.dxftype()
        try:
            if t in ("TEXT", "MTEXT", "ATTRIB"):
                txt = _txt(e)
                if txt:
                    parts.append(txt.replace("\\P", "\n"))  # MTEXT 换行控制码 → 真换行
                _note(e, txt)
                if t == "ATTRIB":
                    flags["attrib"] = True
            elif t == "DIMENSION":
                flags["dim"] = True
            elif t in ("INSERT", "ATTDEF"):
                flags["block"] = True
                _bn = ""
                try:
                    _bn = e.dxf.name or ""
                except Exception:                                  # noqa: BLE001
                    pass
                if t == "INSERT":
                    _walk_geo(e, 0)                    # 几何/属性值证据：每次插入都收
                    if _bn and _bn not in blk_appended:
                        blk_appended.add(_bn)
                        parts.extend(_walk_block(e, 0))
            elif t in ("LWPOLYLINE", "POLYLINE"):
                try:
                    if getattr(e, "closed", False):
                        flags["closed"] = True
                except Exception:                                  # noqa: BLE001
                    pass
        except Exception:
            continue
    # —— 标题栏字段「值」探测（图号/图名）：三级证据，见 _probe_fields ——
    _f, _ls = _probe_fields(recs, pairs)
    flags["fields"] = _f
    flags["labels_seen"] = _ls
    flags["text_records"] = len(recs)
    flags["attrib_pairs"] = len(pairs)
    return "\n".join(parts), flags


def _merge_component_evidence(scan, report):
    """把板件检查时遍历到的块/属性/轮廓/尺寸证据并回全图语义信号。

    `_collect_dxf_signals` 只看模型空间顶层实体；真实图纸的图框、标题栏、板件
    轮廓大半在块里，顶层往往只有一个 INSERT。components 的 `collect_dxf` 用同一套
    `walk_instances` 展开块实例，所以这里把它的计数并回 scan，避免「图里明明有
    封闭矩形/属性块，语义补全度却说缺失」这类假阴性。
    """
    evidence = (report or {}).get("geometry_evidence") or {}
    if evidence.get("dimension"):
        scan["has_dim_entity"] = True
    if evidence.get("insert"):
        scan["has_block"] = True
    if evidence.get("attrib"):
        scan["has_attrib"] = True
    if evidence.get("closed_poly"):
        scan["has_closed_poly"] = True


def analyze_semantic(scan, mode, rep):
    """逐项标注「模型理解这份图所需的关键属性」是否具备。

    返回 list[dict]，每个 dict：
      key     —— 对应 llm_payload / 解析链路里的载荷键（便于溯源）
      cat     —— 分组（身份与归属 / 尺寸与几何 / 材料与工艺 / 部件与数量 / 增强信号）
      name    —— 给人看的属性名
      role    —— 这个属性对模型语义理解的作用
      status  —— ok(已具备) / missing(缺失) / na(待评估，本格式无法判断)
      advice  —— 缺失时怎么补
      evidence—— 命中的证据（可选）
    """
    text = (scan.get("text") or "")
    low = text.lower()
    # details 未使用（pyflakes 警告），移除
    # ★ 2026-10-28 文字读不到 ≠ 图纸缺属性：DWG 转码失败时 text 为空，
    #   文本类信号一律「待评估(na)」而非「缺失」——缺失是说「图上没有」，
    #   na 是说「本次体检读不到，下不了结论」。两者给用户的指引完全不同。
    _txt_ok = bool(text.strip())

    def has_any(kws, s=low):
        return any(k.lower() in s for k in kws)

    # —— 各信号是否具备（None 表示本格式无法判断，标 na）——
    # ★ 2026-11-19：尺寸信号改为「DIMENSION 实体 OR 尺寸文本」——
    #   旧口径只看实体，DXF 里写「680×539×18mm」但没有 DIMENSION 的图会被判缺失，
    #   而同一项的提示语恰恰写着「补 DIMENSION 标注或 ∅8.2/R5/2709mm 文本」，自相矛盾。
    _has_dim_entity = scan.get("has_dim_entity")
    _text_dim = bool(DIM_PAT.search(text)) if _txt_ok else False
    if _has_dim_entity is None:
        has_dim = _text_dim if _txt_ok else None
    else:
        has_dim = bool(_has_dim_entity) or _text_dim
    has_thk = bool(THK_PAT.search(text)) or bool(THK_PAT2.search(text)) if _txt_ok else None
    has_unit = bool(UNIT_PAT.search(text)) if _txt_ok else None
    # 明细栏特征与 §5 的 BOM_KW 共用一份词表（旧实现的临时元组漏了 bom/备注/明细表）
    has_bom = has_any(BOM_KW) if _txt_ok else None
    has_material = (has_any(MATERIAL_KW) or has_any(("材质",))) if _txt_ok else None
    # has_title 未使用（pyflakes 警告），移除
    # ★ 2026-10-29 图号/图名改成只认「值」：旧写法 `"图号" in text or has_title` 查的是
    #   标题栏上永远印着的栏目名，字段空着也恒真（实证：无锡26040271混油门单 4 个门洞
    #   都印「图号：」，全图没有任何图号值，体检却报「✅ 已具备」）。
    #   现在必须从属性块 tag→值 / 同一栏文字 / 标签邻近文字 三级证据里真读到值才算具备，
    #   并把读到的值作为 evidence 显示出来，用户一眼能核对体检说的是哪张图、值对不对。
    fields = scan.get("fields") or {}
    labels_seen = scan.get("labels_seen") or {}
    # 调用方只给了拼好的文字、没给字段探测结果（老 scan、纯文本入口）→
    # 退化成「按行探测」：至少「图号 A0-001」写在同一行还能认出来。
    # 只在两者都空时兜，探测过但确实没值时不能兜（否则又回到认栏目名的假阳性）。
    if _txt_ok and not fields and not labels_seen:
        fields, labels_seen = _fields_from_lines(
            [ln for ln in text.splitlines() if ln.strip()])

    def _field_state(fname):
        """返回 (present, value, via)：present=None 表示文字读不到（待评估），
        False 表示确实没有值（再按 labels_seen 区分「栏位空着」与「没这栏」）。"""
        if not _txt_ok:
            return None, "", ""
        f = fields.get(fname) or {}
        v = str(f.get("value") or "")
        return bool(v), v, str(f.get("via") or "")

    def _is_near(via):
        """这个值是靠「标签邻近另一条文字」读来的吗？（三级证据里最弱的一级）
        ①属性块 ②同一栏文字 都是字面绑定，只有③是按坐标猜的。"""
        return "邻近" in (via or "")

    def _field_advice(fname, present, value, hint, weak=False):
        """一句话说明当前状态。
        缺失时区分「有栏位没填值」和「图上根本没这栏」；读不到文字则不下结论；
        具备时只给一句确认（读到的值和来源由 evidence/via 单独回显，不在这儿重复）；
        邻近猜出来的值单独说清「这是按位置推断的，可能读串到隔壁栏」——
        判「偏弱」不判「已具备」，与项目口径「推断值必须可识别」一致。"""
        if present and weak:
            return ("值「%s」是按标签坐标邻近猜出来的（标签和值是两条独立文字），"
                    "有可能读串到隔壁栏 —— 请核一眼；把标签与值写进同一条文字"
                    "（如「图号：A0-001」）或做成属性块，体检就能确定地读" % value)
        if present:
            return "标题栏里这一栏已填写，模型可直接取用"
        if present is None:
            return hint
        if labels_seen.get(fname):
            label = "图名/名称" if fname == "图名" else fname
            return "标题栏有「%s」这一栏，但图上读不到填进去的值 —— %s" % (label, hint)
        label = "图名/名称" if fname == "图名" else fname
        return "图上找不到「%s」栏位 —— %s" % (label, hint)

    has_draw_no, ev_draw_no, via_draw_no = _field_state("图号")
    has_draw_name, ev_draw_name, via_draw_name = _field_state("图名")
    weak_draw_no = _is_near(via_draw_no)
    weak_draw_name = _is_near(via_draw_name)

    has_comp = has_any(COMP_KW) if _txt_ok else None
    has_block = scan.get("has_block")          # DXF: bool；PDF/DWG: None
    has_attrib = scan.get("has_attrib")
    has_closed = scan.get("has_closed_poly")
    has_vector = scan.get("has_vector")

    # 轮廓/几何候选：DXF 看封闭多段线；PDF 看有没有矢量图元；其余 na
    if has_closed is not None:
        has_contour = has_closed
    elif has_vector is not None:
        has_contour = has_vector
    else:
        has_contour = None
    # 尺寸锚定：既有尺寸标注又有几何轮廓，模型才能把尺寸对到具体板件
    if has_dim is None or has_contour is None:
        has_anchor = None      # 任一证据缺失（含读不到）→ 无法判断，不误报缺失
    else:
        has_anchor = bool(has_dim and has_contour)

    def A(cat, name, key, role, present, advice, evidence="", via="", weak=False):
        if present is None:
            st = "na"
        elif present:
            # ★ 2026-10-29 三级证据分级：属性块 / 同一栏文字 = 已具备(ok)；
            #   只有「标签邻近另一条文字」这一级是按坐标猜的 → 偏弱(weak)，
            #   值照样回显，但状态不冒充「已具备」，让用户去核一眼。
            st = "weak" if weak else "ok"
        else:
            st = "missing"
        d = {"cat": cat, "name": name, "key": key, "role": role,
             "status": st, "advice": advice}
        # ★ 2026-10-29：evidence/via 只有图号、图名这类「值」字段才给。
        #   体检说「已具备」时必须把读到的值亮出来，用户能一眼核对；
        #   说「缺失」时要说清是从哪找过的（属性块/同栏文字/邻近文字），
        #   否则用户无从判断是「图上真没有」还是「体检没找对地方」。
        if evidence:
            d["evidence"] = evidence
        if via:
            d["via"] = via
        return d

    items = []
    # —— 身份与归属 ——
    # ★ 2026-11-30（用户口径「图号不需要检查」）：图号仍由解析/落库按 B 口径
    #   取标题栏或来源文件名，但不再进入图纸检查评分；这里只保留图名。
    items.append(A("身份与归属", "图纸名称", "product.名称",
                   "产品叫什么，模型据此生成可读的构件树根节点",
                   has_draw_name,
                   _field_advice("图名", has_draw_name, ev_draw_name,
                                 "在标题栏把图名/名称填上，"
                                 "否则产品名被泛化（如一律叫「装配体」）",
                                 weak=weak_draw_name),
                   ev_draw_name, via_draw_name, weak=weak_draw_name))

    # —— 尺寸与几何 ——
    items.append(A("尺寸与几何", "尺寸标注", "drawn_dimensions_mm",
                   "模型最信任的尺寸来源，决定板件长/宽/孔径",
                   has_dim,
                   "补 DIMENSION 标注或 ∅8.2/R5/2709mm 文本，否则尺寸靠包围盒估算、误差大"))
    items.append(A("尺寸与几何", "单位声明", "unit",
                   "缺单位尺寸量级可能差 10 倍（mm↔cm）",
                   has_unit,
                   "图面注明 mm/cm/m，或在首页「图纸单位」手动指定"))
    items.append(A("尺寸与几何", "封闭轮廓/几何", "candidate_parts",
                   "部件形状的候选来源，无轮廓则模型无从拆件",
                   has_contour,
                   "确保部件轮廓是封闭多段线/填充；散线或都画在辅助层会被过滤"))
    items.append(A("尺寸与几何", "尺寸锚定", "dimension_anchors",
                   "仅检查全图同时存在尺寸与轮廓信号，未验证一一绑定",
                   has_anchor,
                   "需在正式解析中核对尺寸锚定证据；本项具备信号时仍标偏弱",
                   weak=bool(has_anchor)))

    # —— 材料与工艺 ——
    items.append(A("材料与工艺", "材质标注", "product.材质",
                   "模型填 material 的权威来源，缺则材料费静默记 0",
                   has_material,
                   "标题栏/图面标注材质（如实木复合/混油/304 不锈钢/镀锌钢板）；"
                   "图面无标注时可用文件名饰面线索（如「混油门单」），但基材牌号绝不猜"))
    items.append(A("材料与工艺", "技术要求/工艺", "product.技术要求",
                   "封边/孔位/槽位等工艺来源，缺则工艺靠模型猜",
                   has_any(("技术要求", "工艺", "封边", "孔", "槽", "钻孔")),
                   "补技术要求栏（封边/孔位/槽位），否则工艺参数靠模型推断"))

    # —— 部件与数量 ——
    items.append(A("部件与数量", "明细栏/部件表", "assembly_blocks",
                   "模型取部件清单与数量的硬依据，无则只能靠视觉拆件",
                   has_bom,
                   "提供明细栏（序号/代号/名称/数量/材料），模型按行取部件；"
                   "无明细栏时部件与数量都不可靠"))
    items.append(A("部件与数量", "数量线索", "repeat_count",
                   "数量的最硬线索，缺则数量靠模型估算",
                   None if (has_bom is None and has_block is None)
                   else (bool(has_bom) or bool(has_block)),
                   "明细栏写「数量」，或把重复件做成块(Block)，模型按块引用次数算数量"))
    items.append(A("部件与数量", "构件名称", "nearby_text",
                   "部件旁的名称标注，决定部件叫什么、能否对应 ERP",
                   has_comp,
                   "部件旁标注构件名（门板/层板/铰链…），否则部件名泛化难对接 ERP 物料"))

    # —— 增强信号（有则更好，非必须）——
    items.append(A("增强信号", "ATTRIB 属性块", "already_confirmed",
                   "权威直读的产品/部件属性，模型优先采信、覆盖其余推断",
                   has_attrib,
                   "用 ATTRIB 属性块固化关键属性，解析时优先以直读为准、不靠模型猜"))
    items.append(A("增强信号", "FreeCAD 实测", "freecad_geometry",
                   "解析时实测的权威尺寸，胜过像素/轮廓估算",
                   None,
                   "解析启用 FreeCAD/OCCT 实测，板件长/宽/厚与孔位以实测为准"))
    items.append(A("增强信号", "人工确认样本", "human_confirmed_samples",
                   "同类图纸人工确认口径，模型对齐写法与口径",
                   None,
                   "提供已核对的同类图纸样本，模型参考其写法与拆件口径"))

    return items


# ============================================================
# 工具
# ============================================================
def _mb(path):
    try:
        return round(os.path.getsize(path) / 1024 / 1024, 2)
    except Exception:                                          # noqa: BLE001
        return 0.0


def _find_libredwg_ssot():
    """复用**解析链的唯一定位器**（backend/cad_dxf.find_libredwg）找 LibreDWG。

    返回 (name, exe_path)；找不到或模块不可用时返回 (None, None)。

    为什么要这么写（2026-10-21 修复真实缺陷）
    ----------------------------------------
    原实现只用 `shutil.which()` 查 PATH，**不认项目内便携版** `libredwg-*`，
    于是体检恒报「未发现 LibreDWG / ODA，只剩 ezdxf 原生读」这条 warning；
    而真正干活的是 `backend/cad_dxf.find_libredwg()`（查 PATH + 项目根 glob `libredwg-*`
    + 常见安装目录），转换完全正常（实测 `layer1_reader="libredwg"`）。
    → 典型「体检判定」与「执行路径」两套逻辑分歧，会误导用户去装本来就已经有的东西。

    这里改用**点号绝对导入**（不是 spec_from_file_location），以保证与解析链共享
    同一个模块实例，不产生第二份副本（项目铁律：子模块按点号导入）。
    """
    try:
        from backend.cad_dxf import find_libredwg
        name, exe = find_libredwg()
        if exe:
            return name, exe
    except Exception:                                          # noqa: BLE001
        pass
    return None, None


def find_dwg_converters():
    """查本机有没有能把 DWG 转成矢量的转码器。

    降级链（与 backend/cad_parser.py 一致）：LibreDWG(dwg2dxf/dwgread) → ODA File Converter → ezdxf 原生读

    ★ 2026-10-21：LibreDWG 改为复用解析链定位器（见 `_find_libredwg_ssot`），
      便携版 `libredwg-*` 现在能被体检认出来了。
    """
    found = {"libredwg": "", "oda": "", "ezdxf": False}

    # —— LibreDWG：走解析链同一套定位（PATH → 项目内便携版 → 常见安装目录）——
    _name, _exe = _find_libredwg_ssot()
    if _exe:
        found["libredwg"] = _exe
    else:
        # 兜底：解析链模块不可用（单独分发本模块 / 裁剪包）时退回 PATH 探测
        for name in ("dwg2dxf", "dwgread"):
            p = shutil.which(name)
            if p:
                found["libredwg"] = p
                break

    # —— ODA：保留本模块自己的**有界**扫描 ——
    # 为什么不复用 biz_geometry_measure.find_oda()：它兜底会对 C:\ D:\ E:\ 做 os.walk 全盘搜，
    # 未装 ODA 的机器上每次体检都会触发全盘遍历（请求路径上会卡死）。
    oda_roots = (r"C:\Program Files\ODA",
                 r"C:\Program Files (x86)\ODA",
                 r"C:\Program Files\Autodesk")
    for root in oda_roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                if f.lower().startswith("odafcfileconverter"):
                    found["oda"] = os.path.join(dirpath, f)
                    break
            if found["oda"]:
                break
        if found["oda"]:
            break
    try:
        import ezdxf                                           # noqa: F401
        found["ezdxf"] = True
    except Exception:                                          # noqa: BLE001
        found["ezdxf"] = False
    return found


def _layer_is_aux(layer_name):
    low = (layer_name or "").lower()
    return any(k in low for k in AUX_LAYER_KW)


# ============================================================
# 主入口
# ============================================================
# 三视图完整性判据（2026-11-20）：词表已收敛到 common/drawing_views 唯一真源
# （2026-12-02：删掉这里重复的 _VIEW_KW —— 它连「内部结构」都算成正视图，且从未被读取）。
# 只在「柜体图」上要求三视图：单块板件的加工图（"侧板 600x400x18 2块"）没有
# 三视图口径，不能误拦；钣金/部件图同理。柜体图必须出现柜类词。
_CABINET_KW = ("柜体", "吊柜", "地柜", "高柜", "衣柜", "橱柜", "柜")
# 明细表图不靠三视图拆单（表格直接给规格），不纳入视图门禁。
_TABLE_KW = ("明细", "序号", "代号", "材料", "数量")


def view_coverage(text):
    """统计图面文字里的视图角色，返回 {applicable, present, missing, counts, extras, mode}。

    ★ 2026-11-20：计数改走 `common.drawing_views.view_hits` —— 同一标题在模板里
      重复出现只算一次，避免「平面图 ×2」被当成两张平面图；同一行并排写
      「立面图 平面图 侧视图」也能各自认出。
    ★ 2026-12-02：`extras` 报告剖面/大样的识别数（剖面=看内部结构、大样=放大）。
      两类都不占三视图名额，缺了也不判不合规 —— 只用来告诉用户「这张图画了什么」。
    """
    t = str(text or "")
    counts = view_counts(t)
    hits = view_hits(t)
    titles = {v: [h["title"] for h in hits if h["view"] == v]
              for v in ("front", "side", "plan") + EXTRA_VIEWS}
    present = [r for r, n in counts.items() if n > 0]
    missing = [r for r in ("front", "side", "plan") if r not in present]
    extras = {v: len(titles.get(v) or []) for v in EXTRA_VIEWS}
    applicable = any(k in t for k in _CABINET_KW)
    mode = "views"
    if not present and any(k in t for k in _TABLE_KW):
        # 纯明细表图：规格由表格给，不要求三视图
        applicable, mode = False, "table"
    return {"applicable": applicable, "present": present, "missing": missing,
            "counts": counts, "extras": extras, "mode": mode, "titles": titles}


# ============================================================
# 2026-11-24：产品化「图纸检查」报告
# 体检原本回答「能不能解析」；这里回答三个产品问题：
#   1) 图纸是否规范：图框/标题栏/图号/图名/比例/单位/图层
#   2) 线条轮廓是否闭合：闭合/开放轮廓、断点、重复线、自交
#   3) 数据是否清晰：文字层、尺寸标注、明细栏、材质、数量、标注一致性
# 前端只渲染本报告，不在 JS 里做状态映射或评分。
# ============================================================
_TITLE_BLOCK_KW = ("标题栏", "图框", "设计", "制图", "审核", "批准", "图样", "会签")
_SCALE_PAT = re.compile(r"比例\s*[:：]?\s*\d|1\s*[:：]\s*\d+", re.I)
_QUALITY_STATUS_LABEL = {
    "ok": "符合", "warn": "需修正", "fail": "不符合", "na": "无法检查",
    "manual": "人工核对",
}
_QUALITY_SCORE = {"ok": 100, "warn": 70, "fail": 0}

# 2026-11-25：按《CAD绘图标准与规范 20261123_V1.0》抽取的体检规则。
# 这里是「体检口径」的唯一清单：页面只显示这些规则，文档里其余场景条款
# （如 4.2 铁架床/五金表）不冒充已自动检查，统一在规则文档中列明。
_STANDARD_META = {
    "name": "CAD绘图标准与规范",
    "version": "20261123_V1.0",
    "date": "2026-11-23",
    "source": "CAD绘图标准与规范20261123_V1.0.docx",
}
_STANDARD_RULES = [
    {"id": "B01", "clause": "1.1", "group": "standard", "name": "计量单位",
     "requirement": "家具图样一律采用毫米（mm）；尺寸数值为物体真实大小，与绘图比例、视图缩放无关；图面不逐条注写单位。",
     "level": "major", "check_mode": "auto"},
    {"id": "B02", "clause": "1.2", "group": "geometry", "name": "尺寸基准",
     "requirement": "尺寸标注的起点和终点必须落在实际标注点上（开启捕捉）；选错基准会累积误差。",
     "level": "major", "check_mode": "auto"},
    {"id": "B03", "clause": "1.3", "group": "standard", "name": "比例",
     "requirement": "比例写在标题栏「比例」栏及图名下方；同一图样各视图比例一致，不一致时单独标注；按 1:1 建模，比例只在布局/打印时设定，局部详图单独注。",
     "level": "major", "check_mode": "auto"},
    {"id": "B04", "clause": "1.4", "group": "standard", "name": "图线型式",
     "requirement": "粗实线用于图框/标题栏外框与可见轮廓；细实线用于尺寸线、尺寸界线、引出线、剖面线、表格分格线；虚线用于不可见轮廓/开启极限；点划线用于中心线/轴线；双点划线用于假想轮廓/可动极限；波浪线用于断裂边界。",
     "level": "major", "check_mode": "auto"},
    {"id": "B05", "clause": "1.4", "group": "standard", "name": "图线线宽",
     "requirement": "粗实线宽 b 取 0.5~0.7mm，细实线约 b/3；同一图样线宽一致。",
     "level": "major", "check_mode": "auto"},
    {"id": "B06", "clause": "1.5", "group": "standard", "name": "字体字高",
     "requirement": "汉字用长仿宋体/宋体，字高 h≥3.5mm、宽约 0.7h；数字/字母字高≥2.5mm，可直体或 75°斜体；尺寸数字一律直体；图名 7~10 号、标题栏文字 3.5~5 号；同图样一种字体。",
     "level": "minor", "check_mode": "auto"},
    {"id": "B07", "clause": "1.6", "group": "geometry", "name": "轮廓闭合",
     "requirement": "可见轮廓用粗/细实线，不可见结构用虚线，对称图形画细点划线中心线；部件的轮廓线必须闭合。",
     "level": "block", "check_mode": "auto"},
    {"id": "B08", "clause": "2.2", "group": "standard", "name": "图框/标题栏",
     "requirement": "优先采用 A0~A4 基本幅面；家具制图最常用 A3 横式（420×297mm）；标题栏与明细栏的位置、字段应完整。",
     "level": "major", "check_mode": "auto"},
    {"id": "B09", "clause": "2.3", "group": "standard", "name": "标题栏字段",
     "requirement": "标题栏必须有图号、图名、比例、设计/审核/批准、日期、单位名称；图号与图名必须有值，不能只印栏目名。",
     "level": "major", "check_mode": "auto"},
    {"id": "V01", "clause": "2.1", "group": "geometry", "name": "三视图",
     "requirement": "图纸不强制三视图（2026-12-02 用户口径：图纸不一定每张都有，也不做限制）。有立面/侧视/平面则按视图取封闭尺寸；缺视图不阻断解析，改按单视图、明细栏与标注取数，相关行标「单视图来源」、置信度上限 0.5，人工核对。",
     "level": "minor", "check_mode": "auto"},
    {"id": "V05", "clause": "3.1", "group": "geometry", "name": "尺寸标注",
     "requirement": "尺寸三要素（尺寸界线、尺寸线、尺寸数字）齐全；定形尺寸+定位尺寸+总体尺寸不重复、不遗漏；尺寸线不得与其他线重合。",
     "level": "block", "check_mode": "auto"},
    {"id": "V06", "clause": "3.1", "group": "geometry", "name": "尺寸布置",
     "requirement": "尺寸数字注在尺寸线上方，水平字朝上、竖直字朝左；同一尺寸只在一个视图标注；标注分三层：内空、柜体外尺寸、总尺寸，由内向外排列。",
     "level": "minor", "check_mode": "auto"},
    {"id": "V07", "clause": "3.2", "group": "geometry", "name": "孔位标注",
     "requirement": "以 32mm 系统为基础：排孔 Φ5/孔距32/孔深13/前后边距37；三合一杯孔 Φ15、杆孔 Φ8；铰链杯孔 Φ35/距门边21.5~22；层板孔 Φ8/深13；孔径公差±0.1，左右板孔位对称。",
     "level": "major", "check_mode": "auto"},
    {"id": "V08", "clause": "3.3", "group": "geometry", "name": "异形标注",
     "requirement": "半径前加 R、直径前加 Φ、球冠加 SR/SΦ、弧长加小圆弧符号；大于半圆标直径；切角/倒角标 C+边长，45°可省角度，非45°须注角度；自由曲线用网格坐标或 1:1 样板。",
     "level": "minor", "check_mode": "auto"},
    {"id": "D01", "clause": "2.3", "group": "clarity", "name": "明细栏",
     "requirement": "明细栏字段包括序号/编码、部件名称、数量、单位、规格、花色/材质、备注；编码与板件编号一致，名称用规范名称。",
     "level": "block", "check_mode": "auto"},
    {"id": "D02", "clause": "2.3", "group": "clarity", "name": "编号与清单",
     "requirement": "每个部件都要有文字编号和表格清单；按装配顺序编号，编码与板件编号一致。",
     "level": "major", "check_mode": "auto"},
    {"id": "D03", "clause": "2.4", "group": "clarity", "name": "技术要求",
     "requirement": "技术要求写在图纸空白处（通常在标题栏上方或左下），用编号文字逐条说明；精练、无歧义、不前后矛盾；材料说明归标题栏/明细栏，技术要求只写工艺与装配要求。",
     "level": "major", "check_mode": "auto"},
    {"id": "D04", "clause": "3.5", "group": "clarity", "name": "材质与剖面",
     "requirement": "剖切断面画材料剖面符号；木材、人造板、金属（45°细实线，厚度≤2mm涂黑）、玻璃（三条平行斜线）、镜子（密集斜线）按图例表达；多层材料按引出线分格，文字次序与材料层次一致。",
     "level": "major", "check_mode": "auto"},
    {"id": "D05", "clause": "3.6", "group": "clarity", "name": "门板/抽屉功能",
     "requirement": "门板、抽屉除尺寸外还须表达开启方式、五金型号、安装方式；平开门画开启弧/极限位置并注嵌门/盖门/半盖与方向；推拉门画滑动箭头并注导轨/材质；抽屉注滑轨型号与抽面规格；见光板标 JG 并画 45°倒角。",
     "level": "major", "check_mode": "auto"},
    {"id": "D06", "clause": "3.4", "group": "clarity", "name": "障碍物标注",
     "requirement": "定制家具须结合现场复尺，平面图表达墙体、柱子、门窗、梁、踢脚线、插座等障碍物；墙用蓝双线并画剖面，柜体用白/青，标注用红色；标 H/h/w，墙垂直度、地面高差、门窗开启方向；不确定标「待复核」。",
     "level": "major", "check_mode": "auto"},
    {"id": "D08", "clause": "4.2", "group": "clarity", "name": "实木/铁架/五金类",
     "requirement": "实木/铁架床/五金类采用「编码+表格」模式，表格至少含名称、尺寸、数量、材质。",
     "level": "major", "check_mode": "auto"},
]

# 现有质量项 → 标准条款。作用只是回填条款号和检查方式，不改变原有判定。
_QUALITY_STD_MAP = {
    "图号": ("B09", "2.3", "auto"),
    "图纸名称": ("B09", "2.3", "auto"),
    "图框/标题栏": ("B08", "2.2", "auto"),
    "比例": ("B03", "1.3", "auto"),
    "单位声明": ("B01", "1.1", "auto"),
    "图线型式": ("B04", "1.4", "auto"),
    "图线线宽": ("B05", "1.4", "auto"),
    "字体字高": ("B06", "1.5", "auto"),
    "轮廓闭合": ("B07", "1.6", "auto"),
    "三视图": ("V01", "2.1", "auto"),
    "尺寸基准": ("B02", "1.2", "auto"),
    "尺寸标注": ("V05", "3.1", "auto"),
    "尺寸锚定": ("V05", "3.1", "auto"),
    "尺寸布置": ("V06", "3.1", "auto"),
    "孔位标注": ("V07", "3.2", "auto"),
    "异形标注": ("V08", "3.3", "auto"),
    "标注一致性": ("V05", "3.1", "auto"),
    "明细栏/部件表": ("D01", "2.3", "auto"),
    "明细栏字段": ("D01", "2.3", "auto"),
    "数量线索": ("D01", "2.3", "auto"),
    "构件名称": ("D02", "2.3", "auto"),
    "材质标注": ("D04", "3.5", "auto"),
    "材质剖面": ("D04", "3.5", "auto"),
    "技术要求/工艺": ("D03", "2.4", "auto"),
    "门板/抽屉功能": ("D05", "3.6", "auto"),
    "障碍物标注": ("D06", "3.4", "auto"),
    "实木/铁架/五金类": ("D08", "4.2", "auto"),
}


def _quality_item(name, status, detail="", value="", advice="", source=""):
    return {
        "name": name,
        "status": status,
        "label": _QUALITY_STATUS_LABEL.get(status, "需修正"),
        "detail": detail,
        "value": value,
        "advice": advice,
        "source": source,
    }


def _semantic_item(items, name, fail_names=(), source="图面"):
    for item in items or []:
        if item.get("name") != name:
            continue
        status = item.get("status")
        if status == "missing":
            status = "fail" if name in fail_names else "warn"
        elif status == "weak":
            status = "warn"
        elif status not in ("ok", "na"):
            status = "warn"
        return _quality_item(name, status,
                             detail=item.get("role") or "",
                             value=item.get("evidence") or "",
                             advice=item.get("advice") or "",
                             source=item.get("via") or source)
    return None


def _text_present(scan):
    return bool(str((scan or {}).get("text") or "").strip())


def _title_block_item(scan, rep):
    if str(rep.get("ext") or "").lower() in EXT_IMAGE:
        return None      # 位图本来读不到矢量图框，不输出「无法检查」占位
    if not _text_present(scan):
        return None
    if any(k in _norm_label(scan.get("text") or "") for k in _TITLE_BLOCK_KW):
        return _quality_item("图框/标题栏", "ok", detail="图面存在标题栏/图框类文字")
    return _quality_item("图框/标题栏", "fail",
                         detail="图面找不到标题栏/图框文字",
                         advice="补齐标准图框与标题栏（设计/审核/批准/图号/图名/比例）")


def _scale_item(scan):
    if not _text_present(scan):
        return None
    if _SCALE_PAT.search(str(scan.get("text") or "")):
        return _quality_item("比例", "ok", detail="图面存在比例声明")
    return _quality_item("比例", "warn", detail="图面找不到比例声明（如 1:10）",
                         advice="在标题栏补比例；缺比例时量算只能按图幅反推，尺寸易差一个量级")


# ---------------------------------------------------------------- 2026-11-26 图面事实探测
# ★ 用户口径（原话）：「为啥都是人工核对和需核对，没啥用呀，我需要程序检查出来数据异常，
#   且无法检查的放进来也没用呀」。
#   所以这里把原来标「人工核对」的条款尽量改成**可计算判定**：
#   线型 / 线宽 / 字高 / 图层 / 尺寸端点吸附 / 标注叠标 / 圆弧圆标注 / 剖面填充，
#   全部从 DXF 实体属性直读，由程序给 ok / warn / fail 并带数值证据。
#   读不到证据的条款不再输出（不再拿「人工核对」占位）。
_LW_UNSET = (-1, -2, -3)          # BYLAYER / BYBLOCK / DEFAULT：等于没设线宽
_LINETYPE_KINDS = {
    "DASHED": "虚线", "DASHED2": "虚线", "DASHEDX2": "虚线", "HIDDEN": "虚线",
    "CENTER": "点划线", "CENTER2": "点划线", "CENTERX2": "点划线",
    "DASHDOT": "点划线", "DASHDOT2": "点划线", "DASHDOTX2": "点划线",
    "PHANTOM": "双点划线", "PHANTOMX2": "双点划线", "DOT": "点线", "DOT2": "点线",
}
_DIM_KIND = {0: "线性", 1: "对齐", 2: "角度", 3: "直径", 4: "半径", 5: "三点角度", 6: "坐标"}
_STD_HOLE_DIA = (5.0, 8.0, 10.0, 15.0, 35.0)   # 32mm 系统常用孔径（Φ5/Φ8/Φ15/Φ35）
_DIM_TOL_RATIO = 1.0 / 2000.0                   # 吸附容差按图幅：A3 420mm → 0.21mm


def _pt2(value):
    """点 → (x, y)；非法/无穷返回 None。"""
    try:
        x, y = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (-1e12 < x < 1e12 and -1e12 < y < 1e12):
        return None
    return (x, y)


def _probe_draft(doc, ents=None):
    """一次遍历模型空间，抽出「能机器判」的图面事实。

    只读实体属性，不改解析链路、不猜语义；返回纯 dict（可缓存、可 JSON 化）。
    checked=False 时上层规则直接不输出，绝不拿「无法检查」凑数。
    ents: 调用方已 list(doc.modelspace()) 过的实体列表 —— 传进来就复用，
          不再重复取一次模型空间（大图 2698+ 实体时省一遍遍历）。
    """
    lw_raw, lt_raw, texts, dim_ents, arcs, circles = [], [], [], [], [], []
    layers = {}
    out = {
        "checked": False, "entities": 0,
        "sheet_w": 0.0, "k_mm": 1.0,
        "layers": layers,
        "lineweight": {"total": 0, "levels": {}, "unset": 0},
        "linetype": {"total": 0, "kinds": {}, "continuous": 0},
        "text": {"count": 0, "heights": {}, "oblique": 0},
        "dims": {"count": 0, "kinds": {}, "snapped": 0, "loose": 0, "half": 0,
                 "max_gap": 0.0, "overlap": 0, "far": 0, "dim_dia": [], "dim_rad": []},
        "arc": {"count": 0, "radii": []},
        "circle": {"count": 0, "diameters": []},
        "hatch": 0, "hatch_patterns": {}, "text_body": "",
    }
    try:
        msp = ents if ents is not None else doc.modelspace()
    except Exception:                                        # noqa: BLE001
        return out

    pts, xs, ys, body_parts = [], [], [], []

    def _touch(p):
        if not p:
            return
        pts.append(p)
        xs.append(p[0])
        ys.append(p[1])

    for e in msp:
        try:
            t = e.dxftype()
            layer = str(e.dxf.get("layer", "0") or "0")
            lw_raw.append((layer, int(e.dxf.get("lineweight", -1))))
            lt_raw.append((layer, str(e.dxf.get("linetype", "BYLAYER") or "BYLAYER").upper()))
            layers.setdefault(layer, 0)
            layers[layer] += 1
            out["entities"] += 1
        except Exception:                                    # noqa: BLE001
            continue
        try:
            if t == "LINE":
                _touch(_pt2(e.dxf.start)); _touch(_pt2(e.dxf.end))
            elif t == "LWPOLYLINE":
                for p in e.get_points("xy"):
                    _touch(_pt2(p))
            elif t == "POLYLINE":
                for v in e.vertices:
                    _touch(_pt2(v.dxf.location))
            elif t == "ARC":
                _touch(_pt2(e.dxf.center))
                arcs.append(abs(float(e.dxf.radius)))
            elif t == "CIRCLE":
                _touch(_pt2(e.dxf.center))
                circles.append(abs(float(e.dxf.radius)))
            elif t == "TEXT":
                # AutoCAD 把部分中文存成 \U+XXXX；正文同样要解码，否则
                # text_body 里仍是「\U+5716\U+6A23…」，下游按文字判读会漏。
                texts.append((decode_cad_text(str(e.dxf.get("text") or "")),
                              abs(float(e.dxf.get("height") or 0.0)),
                              abs(float(e.dxf.get("oblique") or 0.0))))
            elif t == "MTEXT":
                texts.append((decode_cad_text(str(e.plain_text() or "")),
                              abs(float(e.dxf.get("char_height") or 0.0)), 0.0))
            elif t == "DIMENSION":
                dim_ents.append(e)
            elif t == "HATCH":
                out["hatch"] += 1
                # ★ 2026-12-02 用户口径「图案填充类型一样就是对应的材质」：
                #   pattern 名直接读 DXF 底层（SOLID / ANSI31 / AR-SAND / 自定义名），
                #   不猜中文材质。同 pattern 即同材质，按 (pattern, 图层) 计数后
                #   交给 _material_section_item 呈现，映射表另行维护。
                _pn = str(e.dxf.get("pattern_name") or "SOLID").strip() or "SOLID"
                _pn = _pn.upper()
                _ly = str(e.dxf.get("layer") or "0")
                _hp = out["hatch_patterns"].setdefault(_pn, {"n": 0, "layers": {}})
                _hp["n"] += 1
                _hp["layers"][_ly] = _hp["layers"].get(_ly, 0) + 1
        except Exception:                                    # noqa: BLE001
            continue

    # 图幅：用所有端点包围盒最长边当「图纸全幅」，把绝对单位换算成 A3 等效 mm。
    # 这样即便图以 0.1mm / 英寸绘制，字高与吸附容差的判定仍然成立。
    if xs and ys:
        w, h = (max(xs) - min(xs)), (max(ys) - min(ys))
        out["sheet_w"] = round(max(w, h), 2)
        if out["sheet_w"] > 0:
            out["k_mm"] = round(420.0 / out["sheet_w"], 6)

    # 图层表：线宽/线型只在这里读一次，供 BYLAYER 解析
    lyr_lw, lyr_lt = {}, {}
    try:
        for lyr in doc.layers:
            try:
                name = str(lyr.dxf.name)
                lyr_lw[name] = int(lyr.dxf.get("lineweight", -1))
                lyr_lt[name] = str(lyr.dxf.get("linetype", "CONTINUOUS") or "CONTINUOUS").upper()
            except Exception:                                # noqa: BLE001
                continue
    except Exception:                                        # noqa: BLE001
        pass

    lwp = out["lineweight"]
    for layer, elw in lw_raw:
        lwp["total"] += 1
        v = elw
        if v in _LW_UNSET:
            v = lyr_lw.get(layer, -1)
        if v in _LW_UNSET:
            lwp["unset"] += 1
            continue
        mm = round(float(v) / 100.0, 2)                      # DXF lineweight 以 1/100mm 存
        lwp["levels"][mm] = lwp["levels"].get(mm, 0) + 1

    ltp = out["linetype"]
    for layer, elt in lt_raw:
        ltp["total"] += 1
        v = elt
        if v in ("BYLAYER", "BYBLOCK", ""):
            v = lyr_lt.get(layer, "CONTINUOUS")
        v = str(v or "CONTINUOUS").upper()
        if v.startswith("CONTINUOUS"):
            ltp["continuous"] += 1
            continue
        ltp["kinds"][v] = ltp["kinds"].get(v, 0) + 1

    k = out["k_mm"]
    tp = out["text"]
    for body, height, oblique in texts:
        tp["count"] += 1
        if height > 0:
            # 字高按图纸原值记（家具 DXF 基本以 mm 绘图）；若整图中位字高 <1，
            # 说明单位是英寸/米，_font_item() 再用 k_mm 折算。
            raw = round(height, 2)
            tp["heights"][raw] = tp["heights"].get(raw, 0) + 1
        if oblique > 0.1:
            tp["oblique"] += 1
        if body.strip():
            body_parts.append(body.strip())
    out["text_body"] = "\n".join(body_parts)

    # 尺寸端点吸附：标注定义点必须落在真实图元端点/圆心上（等价于「开捕捉」）
    dp = out["dims"]
    dp["count"] = len(dim_ents)
    if dim_ents and pts:
        tol = max(out["sheet_w"], 1.0) * _DIM_TOL_RATIO
        grid = {}
        for p in pts:
            grid.setdefault((int(p[0] // tol), int(p[1] // tol)), []).append(p)

        def _near(p, r=1):
            ix, iy = int(p[0] // tol), int(p[1] // tol)
            best = None
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    for q in grid.get((ix + dx, iy + dy), ()):
                        d = math.hypot(p[0] - q[0], p[1] - q[1])
                        if best is None or d < best:
                            best = d
            return best

        mids = []
        _near_cache = {}

        def _gap(p):
            key = (round(p[0], 3), round(p[1], 3))
            if key not in _near_cache:
                g = _near(p)
                if g is None or g > tol * 2:
                    g2 = _near(p, 6)
                    if g2 is not None and (g is None or g2 < g):
                        g = g2
                _near_cache[key] = g
            return _near_cache[key]

        for d in dim_ents:
            try:
                kind = int(d.dxf.get("dimtype", 0)) & 7
            except Exception:                                # noqa: BLE001
                kind = 0
            lbl = _DIM_KIND.get(kind, "其他")
            dp["kinds"][lbl] = dp["kinds"].get(lbl, 0) + 1
            # 直径/半径标注的实测值也是「异形是否有标注」的证据（不必再写成 Φ/R 文字）
            try:
                meas = float(d.dxf.get("measurement"))
            except Exception:                                # noqa: BLE001
                meas = 0.0
            if meas > 0:
                if kind == 3:
                    dp["dim_dia"].append(round(meas, 2))
                elif kind == 4:
                    dp["dim_rad"].append(round(meas, 2))
            ends = []
            for key in ("defpoint", "defpoint2"):
                try:
                    p = _pt2(d.dxf.get(key))
                except Exception:                            # noqa: BLE001
                    p = None
                if p:
                    ends.append((key, _gap(p)))
            if not ends:
                continue
            hit = [g for _, g in ends if g is not None and g <= tol * 2]
            if len(hit) == len(ends):
                dp["snapped"] += 1
            elif hit:
                dp["half"] += 1
            else:
                dp["loose"] += 1
                for _, g in ends:
                    if g is None:
                        dp["far"] += 1
                    else:
                        dp["max_gap"] = max(dp["max_gap"], round(g, 2))
            try:
                tm = _pt2(d.dxf.get("text_midpoint"))
            except Exception:                                # noqa: BLE001
                tm = None
            if tm:
                mids.append(tm)
        # 叠标：同一位置重复放置尺寸文字（≤2 倍容差）
        if len(mids) > 1:
            mto = tol * 2
            seen = {}
            for p in mids:
                key = (round(p[0] / mto), round(p[1] / mto))
                seen[key] = seen.get(key, 0) + 1
            dp["overlap"] = sum(v - 1 for v in seen.values() if v > 1)

    out["arc"]["count"] = len(arcs)
    out["arc"]["radii"] = [round(r, 2) for r in arcs]
    out["circle"]["count"] = len(circles)
    out["circle"]["diameters"] = [round(r * 2.0, 2) for r in circles]
    out["checked"] = True
    return out


def _layer_item(rep):
    layers = (rep.get("details") or {}).get("layers") or {}
    if not layers:
        return None
    total = sum(int(v or 0) for v in layers.values())
    zero = int(layers.get("0") or 0)
    aux = [name for name in layers if _layer_is_aux(name)]
    if len(aux) == len(layers):
        return _quality_item("图层", "fail", value=f"{len(aux)}/{len(layers)} 个辅助层",
                             detail="所有图元都在辅助类图层（%s），正式解析会整层过滤" % "、".join(sorted(layers)[:4]),
                             advice="把部件轮廓/标注移到正式图层，辅助层只放中心线/标注/图框")
    if total and zero == total:
        return _quality_item("图层", "warn", value=f"{zero} 个实体全在 0 层",
                             detail="全部图元画在默认 0 层，轮廓/标注/辅助线无法按图层区分，"
                                    "解析只能靠几何猜，标注与轮廓会互相污染",
                             advice="按用途分层：轮廓层、标注层、辅助/中心线层、图框层；"
                                    "至少把标注与辅助线移出轮廓层")
    if aux:
        # ★ 2026-11-26：辅助层里有「图框/文字/标注/中心线/填充」是正确用法，不算异常；
        #   只有拿通用辅助层（如 aux、构造线）装过半实体，才说明轮廓画错层了。
        soft = ("图框", "border", "title", "标题", "文字", "text", "标注", "dim", "尺寸",
                "中心", "center", "轴线", "hatch", "填充", "引线", "说明", "剖")
        bad = [n for n in aux if not any(k in str(n).lower() for k in soft)]
        if bad and sum(int(layers[n] or 0) for n in bad) >= max(1, total // 2):
            return _quality_item(
                "图层", "warn",
                value="%d 个通用辅助层承载 %d/%d 个实体"
                      % (len(bad), sum(int(layers[n] or 0) for n in bad), total),
                detail="实体主要画在辅助层（%s）：正式解析会整层过滤，轮廓可能被当成辅助线丢掉"
                       % "、".join(sorted(bad)[:4]),
                advice="把部件轮廓移到正式图层；辅助层只放中心线/标注/图框/填充")
        return _quality_item(
            "图层", "ok", value=f"{len(layers)} 个图层 · {total} 个实体",
            detail="辅助层只承载图框/文字/标注类内容（%s），部件轮廓不在辅助层"
                   % "、".join(sorted(aux)[:4]),
            source="图层 × 实体计数")
    return _quality_item("图层", "ok", value=f"{len(layers)} 个图层 · {total} 个实体",
                         detail="没有发现辅助类图层参与，也没有全堆在 0 层")


def _text_layer_item(rep, scan):
    ext = str(rep.get("ext") or "").lower()
    if ext in EXT_IMAGE:
        return _quality_item("文字层", "na", detail="位图没有文字层，需 OCR/人工核对")
    details = rep.get("details") or {}
    text_chars = int(details.get("text_chars") or 0)
    if text_chars > 0:
        return _quality_item("文字层", "ok", value=f"{text_chars} 字符",
                             detail="能读到文字层，标题栏/明细栏有可读依据")
    pages_no_text = details.get("pages_no_text") or []
    if pages_no_text:
        return _quality_item("文字层", "fail", value=f"{len(pages_no_text)} 页无文字",
                             detail="页面没有文字层，标题栏与明细栏读不到",
                             advice="改传矢量 PDF，或先做 OCR 后再解析")
    return _quality_item("文字层", "fail", detail="没有读到任何文字",
                         advice="检查图纸是否只有图元没有标注；补齐文字/明细栏后重新体检")


def _pdf_contour_item(rep):
    paths = (rep.get("details") or {}).get("pdf_paths") or {}
    total = int(paths.get("paths") or 0)
    if not total:
        return _quality_item("轮廓闭合", "na", detail="PDF 没有抽到矢量路径，无法判断闭合")
    closed, opened = int(paths.get("closed") or 0), int(paths.get("open") or 0)
    if closed == 0:
        status = "fail"
    elif opened > closed:
        status = "warn"
    else:
        status = "ok"
    return _quality_item(
        "轮廓闭合", status,
        value=f"闭合路径 {closed} / 开放路径 {opened}",
        detail="这是 PDF 矢量路径自身 closePath 的统计，标题框、图框、辅助线都计入，"
               "不能当成部件轮廓数量",
        advice=("PDF 统计看不了部件轮廓，判断轮廓是否合格要用 DXF/DWG："
                "把源文件传进来重体检；只看 PDF 时请人工核对板件外轮廓有没有断边"),
        source="PDF 矢量路径",
    )


def _cad_contour_item(rep):
    comp = rep.get("components") or {}
    q = comp.get("contour_quality") or {}
    if q.get("status") != "checked" or not q.get("entities"):
        return _quality_item("轮廓闭合", "na", detail=q.get("reason") or "没有可用于闭合检查的线/多段线")
    closed = int(q.get("closed_contours") or 0)
    opened = int(q.get("open_contours") or 0)
    loose = int(q.get("loose_segments") or 0)
    dangling = int(q.get("dangling_endpoints") or 0)
    duplicate = int(q.get("duplicate_segments") or 0)
    self_cross = int(q.get("self_intersections") or 0)

    # ★ 2026-11-26 用户口径「排除虚线和尺寸线」「我看了是闭合的」：
    #   家具图是多块板拼画，一条线的端头经常直接顶在另一条线上（T 接），
    #   这在 CAD 里就是闭合画法，不能算缺口。所以：
    #   1) 只有「3mm 内没有任何其他线」的孤立断头才计入断点；
    #   2) 虚线段、尺寸线/文字层的端点一律不计。
    _geo_dang = dangling
    _touch = int(q.get("dangling_touch") or 0)
    _real_total = int(q.get("real_dangling") or 0)
    _touch_layers = q.get("dangling_touch_layers") or {}
    _items = q.get("dangling_items") or []      # 只含孤立断头
    _NOTE_KW = ("标注", "尺寸", "文字", "图框", "标题", "引线", "中心", "hatch", "填充",
                "辅助", "构造", "剖", "defpoints")
    _HIDDEN_KW = ("虚线", "hidden", "dashed", "不可见")

    def _kind(it):
        """断点归因：实线轮廓=真缺口；虚线=不可见轮廓没画完；标注/文字=不是缺口。"""
        ls = [str(x).lower() for x in (it.get("layers") or [])]
        if not ls:
            return "unknown"
        if all(any(k in x for k in _HIDDEN_KW) for x in ls):
            return "hidden"
        if all(any(k in x for k in _NOTE_KW) or _layer_is_aux(x) for x in ls):
            return "note"
        return "real"

    _real_items = [it for it in _items if _kind(it) == "real"]
    _hidden_items = [it for it in _items if _kind(it) == "hidden"]
    _note_items = [it for it in _items if _kind(it) == "note"]
    _unknown_items = [it for it in _items if _kind(it) == "unknown"]
    if _items:
        _real_dang = len(_real_items)
        if _real_total > len(_items):
            _real_dang = int(round(_real_total * len(_real_items) / len(_items)))
    else:
        _real_dang = _real_total

    _touch_real = sum(v for k, v in _touch_layers.items() if _kind({"layers": [k]}) == "real")
    _touch_hidden = sum(v for k, v in _touch_layers.items() if _kind({"layers": [k]}) == "hidden")
    _touch_note = sum(v for k, v in _touch_layers.items() if _kind({"layers": [k]}) == "note")

    if closed == 0 and (opened or loose):
        status = "fail"
    elif loose and loose > max(closed, 1) * 5:
        status = "warn"
    elif _real_dang or duplicate or self_cross:
        status = "warn"
    elif closed > 0:
        status = "ok"
    else:
        status = "na"
    detail_bits = [
        f"闭合轮廓 {closed}", f"开放链 {opened}", f"独立线段 {loose}", f"断点 {_real_dang}",
    ]
    if duplicate:
        detail_bits.append(f"重复线 {duplicate}")
    if self_cross:
        detail_bits.append(f"自交 {self_cross}")

    def _fmt(items, n=4):
        return "、".join("(%.1f, %.1f)→(%.1f, %.1f) 长%.1f%s" % (
            float(it["x"]), float(it["y"]),
            float((it.get("to") or [it["x"], it["y"]])[0]), float((it.get("to") or [it["x"], it["y"]])[1]),
            float(it.get("len") or 0),
            ("@" + "/".join(it.get("layers") or [])) if it.get("layers") else "")
            for it in items[:n])

    _ptxt = ""
    if _geo_dang:
        _sub = []
        if _real_dang:
            _sub.append("孤立悬空断头 %d 处（3mm 内没有任何线，见坐标）%s"
                        % (_real_dang, _fmt(_real_items, 8)))
        if _touch:
            _sub.append("线头顶在别的线上（T 接画法，不是缺口）%d 处：实线 %d / 虚线 %d / 标注尺寸 %d"
                        % (_touch, _touch_real, _touch_hidden, _touch_note))
        if _hidden_items or _note_items:
            _sub.append("其中虚线 %d 处、标注尺寸 %d 处已排除" % (len(_hidden_items), len(_note_items)))
        _ptxt = "；" + "；".join(_sub)
    if status == "ok":
        advice = "所有链在 %.1f 图纸单位容差内闭合，可直接按轮廓拆件" % float(q.get("tolerance") or 0.5)
    else:
        _todo = []
        if _real_dang:
            _todo.append("有 %d 处线头是孤立悬空的（见上面坐标与另一端）：这是真缺口，回 CAD 把端点接上"
                         "（容差 %.1f 内）" % (_real_dang, float(q.get("tolerance") or 0.5)))
        elif _touch:
            _todo.append("图上 %d 个线头都不是缺口：它们顶在另一条线上（T 接），视觉闭合、拓扑不闭合，"
                         "不需要改图" % _touch)
        if loose:
            _todo.append("这 %d 条独立线段不构成轮廓（多为尺寸线、引出线、碎线）："
                         "确认它们不属于部件边，或并入多段线后再解析" % loose)
        if duplicate:
            _todo.append("有 %d 段重复线：重叠线会让同一个面被算两次，删重复段后重跑" % duplicate)
        if self_cross:
            _todo.append("有 %d 处自交：轮廓自交算不出正确面积，回 CAD 修形" % self_cross)
        advice = "；".join(_todo) or "轮廓链不完整，回 CAD 核对断点"
    return _quality_item(
        "轮廓闭合", status,
        value=" · ".join(detail_bits),
        detail=f"扫描 {q.get('entities')} 个线/多段线实体；容差 {q.get('tolerance')} 图纸单位{_ptxt}",
        advice=advice,
        source="CAD 模型空间（含块实例展开）",
    )


def _dimension_consistency_item(rep):
    comp = rep.get("components") or {}
    if comp.get("status") != "checked":
        return _quality_item("标注一致性", "na", detail=comp.get("reason") or "本次未做板件标注检查")
    summary = comp.get("summary") or {}
    incomplete = int(summary.get("incomplete") or 0)
    conflicts = 0
    for item in comp.get("items") or []:
        for check in item.get("checks") or []:
            if check.get("rule") == "C10" and check.get("status") != "ok":
                conflicts += 1
    if incomplete or conflicts:
        return _quality_item("标注一致性", "warn", value=f"不完整 {incomplete} 项 · 尺寸冲突 {conflicts} 项",
                             detail="板件标注存在缺项或尺寸与轮廓不一致",
                             advice="在 ③ 页核对对应板件的规格/尺寸/材质；必要时回 CAD 补标")
    return _quality_item("标注一致性", "ok", detail="未发现板件标注缺项或尺寸冲突")


# ---------------------------------------------------------------- 2026-11-25 标准专项
# 只从《CAD绘图标准与规范 20261123_V1.0》抽取可落地到体检的条款；
# 能机器判的给 ok/warn/fail，读不到证据的给 manual，绝不把「没读到」冒充「合格」。
_HOLE_TERMS = ("孔", "排孔", "三合一", "铰链", "杯孔", "层板孔")
_HOLE_SYS = re.compile(r"(?:Φ|φ|Ф|Ø)\s*5|孔距\s*32|深\s*13|边距\s*37", re.I)
_HOLE_CON = re.compile(r"(?:Φ|φ|Ф|Ø)\s*15|(?:Φ|φ|Ф|Ø)\s*8|三合一", re.I)
_HOLE_HINGE = re.compile(r"(?:Φ|φ|Ф|Ø)\s*35|21\.5|距门边\s*22", re.I)
_BOM_COLUMNS = (
    ("序号", ("序号",)),
    ("编码", ("编码", "代号")),
    ("名称", ("部件名称", "名称")),
    ("数量", ("数量",)),
    ("单位", ("单位",)),
    ("规格", ("规格",)),
    ("材质", ("材质", "花色", "材料")),
    ("备注", ("备注",)),
)


def _text_of(scan):
    return str((scan or {}).get("text") or "")


def _is_cabinet_text(text):
    return any(k in str(text or "") for k in _CABINET_KW)


def _three_view_item(rep):
    views = (rep.get("details") or {}).get("views") or {}
    if not views:
        return None          # 没有视图识别结果 → 不输出（不再拿「人工核对」占位）
    if views.get("mode") == "table":
        return None          # 明细表图本来不要求三视图，不是异常
    if not views.get("applicable"):
        return None          # 已判为非柜体图，不适用
    missing = list(views.get("missing") or [])
    counts = views.get("counts") or {}
    value = "主视 %s · 俯视 %s · 左视 %s" % (
        counts.get("front", 0), counts.get("plan", 0), counts.get("side", 0))
    if not missing:
        return _quality_item("三视图", "ok", value=value,
                             detail="主视图/俯视图/左视图均已识别",
                             advice="三视图齐备，可直接按视图取封闭尺寸",
                             source="标准 §2.1")
    cn = {"front": "正视图(立面)", "side": "侧视图(平面图)", "plan": "俯视图(侧立面)"}
    names = "、".join(cn.get(k, k) for k in missing)
    # ★ 2026-12-02 用户口径：图纸不一定每张都画三视图，也不做限制。
    #   缺视图只作为信息性提示（warn），不再判 fail —— fail 会把总分按 0 分摊，
    #   一张结构清晰但只画了平面图+立面图的柜体图会被压到 30 分以下，与实际可用性不符。
    return _quality_item("三视图", "warn", value=value,
                         detail="缺 %s（不阻断解析）" % names,
                         advice="按现有视图+明细栏+标注取数；依赖缺失视图的板件会标「单视图来源」，置信度上限 0.5，需人工核对",
                         source="标准 §2.1")


def _dimension_layout_item(probe):
    """§3.1 尺寸布置：只判程序算得出的「重复叠标」，算不到的（文字朝向/三层排列）不输出。"""
    dp = (probe or {}).get("dims") or {}
    n = int(dp.get("count") or 0)
    if not n:
        return None
    overlap = int(dp.get("overlap") or 0)
    if overlap:
        return _quality_item(
            "尺寸布置", "warn",
            value="叠标 %d 处 / 共 %d 个尺寸" % (overlap, n),
            detail="有 %d 处尺寸文字落在同一位置：同一尺寸被标了两遍，或复制后没改数值" % overlap,
            advice="删掉重复的那一层：同一尺寸只在一个视图标一次；改尺寸要改数值，不能叠一层盖住",
            source="DIMENSION 文字中点")
    return _quality_item("尺寸布置", "ok", value="%d 个尺寸 · 无叠标" % n,
                         detail="未发现尺寸文字重叠（判据：文字中点相距 < 2 倍吸附容差）",
                         source="DIMENSION 文字中点")


def _datum_item(probe):
    """§1.2 尺寸基准：标注定义点是否落在真实图元端点/圆心上 —— 等价于「有没有开捕捉」。"""
    dp = (probe or {}).get("dims") or {}
    n = int(dp.get("count") or 0)
    if not n:
        return None
    snap, loose = int(dp.get("snapped") or 0), int(dp.get("loose") or 0)
    half = int(dp.get("half") or 0)
    gap = float(dp.get("max_gap") or 0)
    far = int(dp.get("far") or 0)
    where = ("最大偏移 %.1f 图纸单位" % gap) if gap else ("%d 个端点离最近图元超过检测半径" % far if far else "")
    if loose and loose >= n * 0.5:
        return _quality_item(
            "尺寸基准", "fail",
            value="%d/%d 个尺寸两端都悬空" % (loose, n),
            detail="有 %d 个尺寸的两个定义点都没落在任何线条端点或圆心上（%s）："
                   "没开对象捕捉，标注量的是随手点的位置，不是部件真实尺寸"
                   % (loose, where or "超出检测半径"),
            advice="在 CAD 打开对象捕捉（端点/交点/圆心），把尺寸界线重拉回真实轮廓端点，再导出体检",
            source="DIMENSION 定义点 × 图元端点")
    if loose or half:
        return _quality_item(
            "尺寸基准", "warn",
            value="两端悬空 %d · 一端悬空 %d · 全吸附 %d" % (loose, half, snap),
            detail="共 %d 个尺寸：%d 个两端都吸附、%d 个只有一端吸附、%d 个两端都悬空%s"
                   % (n, snap, half, loose, ("（%s）" % where) if where else ""),
            advice="核对一端悬空那 %d 个的起点：多为手工输入数值或拖拽标注；改成捕捉端点后重新导出" % half,
            source="DIMENSION 定义点 × 图元端点")
    return _quality_item("尺寸基准", "ok", value="%d 个尺寸两端全部吸附" % snap,
                         detail="%d 个尺寸的两个定义点都落在图元端点/圆心上，基准没有悬空" % snap,
                         source="DIMENSION 定义点 × 图元端点")
    return _quality_item("尺寸基准", "ok", value="%d 个标注端点全部吸附" % snap,
                         detail="%d 个尺寸的定义点都落在图元端点/圆心上，基准没有悬空" % snap,
                         source="DIMENSION 定义点 × 图元端点")


def _line_type_item(probe):
    """§1.4 图线型式：按实体/图层实际线型统计，判中心线、虚线是否缺失。"""
    lt = (probe or {}).get("linetype") or {}
    total = int(lt.get("total") or 0)
    if not total:
        return None
    kinds = dict(lt.get("kinds") or {})
    cont = int(lt.get("continuous") or 0)
    labels = sorted({_LINETYPE_KINDS.get(k, k) for k in kinds})
    src = "实体 linetype × 图层表"
    if not kinds:
        return _quality_item(
            "图线型式", "warn",
            value="%d 个实体全为连续线" % total,
            detail="全图只用 CONTINUOUS：没有点划线中心线、没有虚线不可见轮廓，"
                   "图框/可见轮廓/中心线三者分不开",
            advice="§1.4：中心线与轴线加点划线（CENTER），被遮挡轮廓加虚线（DASHED）；"
                   "图框与可见轮廓用粗实线，尺寸线/剖面线用细实线",
            source=src)
    has_dash = any(_LINETYPE_KINDS.get(k) == "虚线" for k in kinds)
    has_center = any(_LINETYPE_KINDS.get(k) in ("点划线", "双点划线") for k in kinds)
    if not has_center:
        return _quality_item(
            "图线型式", "warn",
            value="%d 个实体 · 线型 %s" % (total, "、".join(labels)),
            detail="有虚线但缺中心线（点划线）：对称件/孔列的中心位置没有基准线，"
                   "对称关系只能靠眼睛判断",
            advice="给对称中心、孔列轴线补 CENTER 点划线；缺中心线的图，镜像/对称件容易解析成两个独立件",
            source=src)
    if not has_dash:
        return _quality_item(
            "图线型式", "warn",
            value="%d 个实体 · 线型 %s" % (total, "、".join(labels)),
            detail="有点划线但缺虚线：被遮挡的轮廓（背板/内层板厚）没有表达",
            advice="被遮挡结构按 §1.4 用 DASHED 补；确认无遮挡结构时此项可忽略",
            source=src)
    if len(kinds) > 4:
        return _quality_item(
            "图线型式", "warn",
            value="%d 个实体 · %d 种非连续线型" % (total, len(kinds)),
            detail="用了 %d 种线型（%s）：标准只应出现虚线/点划线/双点划线/波浪线四类，"
                   "自定义线型在别的机器上会显示走样"
                   % (len(kinds), "、".join(sorted(kinds)[:6])),
            advice="收敛到四类：DASHED / CENTER / PHANTOM / 波浪线",
            source=src)
    return _quality_item("图线型式", "ok",
                         value="连续 %d · %s" % (cont, "、".join(labels)),
                         detail="虚线、中心线都在用，非连续线型 %d 种在规范范围内" % len(kinds),
                         source=src)


def _line_width_item(probe):
    """§1.4 图线线宽：直读 DXF lineweight（1/100mm），判有没有设、够不够粗、档位乱不乱。"""
    lw = (probe or {}).get("lineweight") or {}
    total = int(lw.get("total") or 0)
    if not total:
        return None
    levels = dict(lw.get("levels") or {})
    zero = int(levels.pop(0.0, 0))          # 线宽=0：DXF 里的「最细线」，单独算
    unset = int(lw.get("unset") or 0)
    src = "DXF lineweight × 图层表"
    extra = ("；另有 %d 个实体线宽=0（打印为最细线）" % zero) if zero else ""
    if not levels and not zero:
        return _quality_item(
            "图线线宽", "warn",
            value="%d 个实体全部未设线宽" % total,
            detail="实体与图层都没指定线宽（全 BYLAYER/DEFAULT），出图会一律按 0.25mm 打印："
                   "图框、可见轮廓和尺寸线一样粗",
            advice="设两档：粗实线 0.5~0.7mm（图框、可见轮廓），细实线约 b/3（尺寸线、剖面线）",
            source=src)
    if not levels:
        return _quality_item(
            "图线线宽", "warn",
            value="%d 个实体线宽=0" % zero,
            detail="全图线宽都是 0（最细线）：轮廓与尺寸线同样细，打印后几乎看不见边框" + extra,
            advice="给轮廓层设 0.5~0.7mm、标注层 0.18~0.25mm，不要用 0 线宽出图",
            source=src)
    hi, lo = max(levels), min(levels)
    if unset and unset >= total * 0.9:
        return _quality_item(
            "图线线宽", "warn",
            value="%d/%d 个实体未设线宽" % (unset, total),
            detail="只有 %d 个实体设了线宽（最粗 %.2fmm），其余走默认：粗细关系基本没建立"
                   % (len(levels), hi),
            advice="轮廓层统一 0.5~0.7mm，标注/剖面层 0.18~0.25mm；不要全丢给 BYLAYER",
            source=src)
    if hi < 0.45:
        return _quality_item(
            "图线线宽", "warn",
            value="最粗 %.2fmm" % hi,
            detail="全图最粗只有 %.2fmm，低于 §1.4 粗实线下限 0.5mm：打印后图框与轮廓不够重%s" % (hi, extra),
            advice="把图框与可见轮廓所在图层线宽提到 0.5~0.7mm",
            source=src)
    if len(levels) > 3:
        return _quality_item(
            "图线线宽", "warn",
            value="%d 档（%.2f~%.2fmm）" % (len(levels), lo, hi),
            detail="线宽 %d 档（%s），超过「粗 b + 细 b/3」两档，粗细关系打印后不可控%s"
                   % (len(levels), "、".join("%.2f" % v for v in sorted(levels)[:6]), extra),
            advice="收敛成两档 0.5~0.7mm 与 0.18~0.25mm，其余改回 BYLAYER",
            source=src)
    if zero:
        return _quality_item(
            "图线线宽", "warn",
            value="%d 档 · 另有 %d 个线宽=0" % (len(levels), zero),
            detail="%d 个实体线宽是 0（打印为最细线），其余 %.2f~%.2fmm：这些 0 线宽多半是图层没设或随手置 0"
                   % (zero, lo, hi),
            advice="把线宽=0 的实体改成所在图层默认，或按用途设 0.18~0.25mm",
            source=src)
    return _quality_item("图线线宽", "ok",
                         value="%d 档 · %.2f~%.2fmm" % (len(levels), lo, hi),
                         detail="粗实线 %.2fmm、细线 %.2fmm，符合 b 与 b/3 两档" % (hi, lo),
                         source=src)


def _font_item(probe):
    """§1.5 字体字高：按 A3 等效 mm 判最小字高与字高档位。"""
    tp = (probe or {}).get("text") or {}
    n = int(tp.get("count") or 0)
    heights = dict(tp.get("heights") or {})
    if not n or not heights:
        return None
    k = float((probe or {}).get("k_mm") or 1.0)
    med = sorted(heights)[len(heights) // 2]
    if 0 < med < 1.0 and k != 1.0:
        # 整图中位字高 <1：单位是英寸/米，按图幅折回 mm 再判
        heights = {round(h * k, 2): c for h, c in heights.items()}
    lo, hi = min(heights), max(heights)
    tiny = sum(c for h, c in heights.items() if h < 2.45)   # 2.48 属舍入噪声，不算违规
    src = "TEXT/MTEXT 字高 × 图幅折算"
    if tiny:
        return _quality_item(
            "字体字高", "fail" if tiny >= n * 0.2 else "warn",
            value="%d/%d 条文字 <2.5mm" % (tiny, n),
            detail="%d 条文字等效字高低于 2.5mm（最小 %.2fmm，按 A3 幅面折算）："
                   "打印或缩微后读不出来" % (tiny, lo),
            advice="提到 ≥2.5mm（正文建议 3.5mm）；图名 7~10mm、标题栏 3.5~5mm",
            source=src)
    if len(heights) > 6:
        return _quality_item(
            "字体字高", "warn",
            value="%d 种字高（%.2f~%.2fmm）" % (len(heights), lo, hi),
            detail="字高 %d 种，同图样没统一：版面散，打印后主次不分" % len(heights),
            advice="按 §1.5 收敛：图名 7~10、标题栏 3.5~5、尺寸数字 3.5、注释 3.5",
            source=src)
    return _quality_item("字体字高", "ok",
                         value="%d 种字高 · %.2f~%.2fmm" % (len(heights), lo, hi),
                         detail="全部文字等效字高 ≥2.5mm，字高档位 %d 种在规范内" % len(heights),
                         source=src)


def _special_shape_item(scan, probe):
    """§3.3 异形标注：图上每个圆弧/圆是否都有对应的 R / Φ 标注（几何 × 文字对得上）。"""
    text = str((scan or {}).get("text") or "")
    arc = (probe or {}).get("arc") or {}
    cir = (probe or {}).get("circle") or {}
    radii = [float(x) for x in (arc.get("radii") or [])]
    dias = [float(x) for x in (cir.get("diameters") or [])]
    if not (text.strip() or radii or dias):
        return None
    r_vals = [float(x) for x in re.findall(r"[Rr]\s*(\d+(?:\.\d+)?)", text)]
    phi_vals = [float(x) for x in re.findall(r"(?:Φ|φ|Ф|Ø)\s*(\d+(?:\.\d+)?)", text)]
    dims_p = (probe or {}).get("dims") or {}
    r_vals += [float(x) for x in (dims_p.get("dim_rad") or [])]
    phi_vals += [float(x) for x in (dims_p.get("dim_dia") or [])]
    k = float((probe or {}).get("k_mm") or 1.0)
    src = "ARC/CIRCLE 半径 × 文字 R/Φ"

    def _hit(val, cands):
        return any(abs(val - c) <= max(0.5, c * 0.02) for c in cands)

    bad_r = [r for r in radii if not _hit(r, r_vals) and not _hit(r * k, r_vals)]
    bad_c = [d for d in dias if not _hit(d, phi_vals) and not _hit(d * k, phi_vals)]
    if not radii and not dias:
        if r_vals or phi_vals:
            return _quality_item(
                "异形标注", "warn",
                value="R %d / Φ %d" % (len(r_vals), len(phi_vals)),
                detail="图上有 R/Φ 标注，但模型空间读不到圆弧或圆实体：标注和几何对不上，"
                       "圆角/圆孔可能被拆成多段线画",
                advice="核对 R/Φ 指向的真实圆角/圆孔；被拆成多段线的圆角要合并成 ARC/CIRCLE，否则算不出半径",
                source=src)
        return None
    if bad_r or bad_c:
        return _quality_item(
            "异形标注", "warn",
            value="缺标 圆弧 %d / 圆 %d" % (len(bad_r), len(bad_c)),
            detail="%d 个圆弧、%d 个圆找不到对应 R/Φ 标注（共圆弧 %d、圆 %d）"
                   % (len(bad_r), len(bad_c), len(radii), len(dias)),
            advice="每个圆弧标 R、每个圆孔标 Φ；大于半圆的弧按 §3.3 标直径；切角标 C+边长，非 45° 补角度",
            source=src)
    return _quality_item(
        "异形标注", "ok",
        value="圆弧 %d · 圆 %d · R %d · Φ %d" % (len(radii), len(dias), len(r_vals), len(phi_vals)),
        detail="每个圆弧/圆都能对上 R/Φ 标注",
        source=src)


def _hole_item(scan, rep):
    t = _text_of(scan)
    if not t.strip():
        return None          # 没有文字层 → 「文字层」那条已经判 fail，这里不重复占位
    has_term = any(k in t for k in _HOLE_TERMS)
    if not has_term:
        if _is_cabinet_text(t):
            return _quality_item("孔位标注", "warn", detail="图上有柜体，但没有读到孔位/排孔/三合一/铰链标注",
                                 advice="按 §3.2 补孔位标注：排孔 Φ5/孔距32/深13/边距37；三合一 Φ15/Φ8；铰链 Φ35/门边21.5~22",
                                 source="标准 §3.2")
        return None      # 图上就没提孔，不是异常，不输出
    # 只在「带孔字」的那一行/那段里抽 Φ 值，避免把圆角 Φ9、管径 Φ38 误当孔
    dias = []
    for line in t.splitlines():
        if not any(k in line for k in ("孔", "三合一", "铰链", "杯孔", "排钻")):
            continue
        dias += [float(x) for x in re.findall(r"(?:Φ|φ|Ф|Ø)\s*(\d+(?:\.\d+)?)", line)]
    nonstd = sorted({d for d in dias if d not in _STD_HOLE_DIA})
    if nonstd:
        return _quality_item(
            "孔位标注", "warn",
            value="非标孔径 " + "、".join("Φ%g" % d for d in nonstd),
            detail="图上读到 Φ%s，不在 32mm 系统常用孔径（Φ5 / Φ8 / Φ10 / Φ15 / Φ35）内："
                   "要么是自定义孔，要么标注写错，排孔规则套不上"
                   % " / ".join("%g" % d for d in nonstd),
            advice="确认这 %d 个孔径是设计需要的异形孔还是笔误；标准孔统一回 Φ5（排孔）/Φ8（杆孔）/"
                   "Φ15（三合一）/Φ35（铰链杯）" % len(nonstd),
            source="ANNOTATION 文字 × 32mm 系统孔径")
    groups = []
    if _HOLE_SYS.search(t):
        groups.append("系统排孔")
    if _HOLE_CON.search(t):
        groups.append("三合一/连接孔")
    if _HOLE_HINGE.search(t):
        groups.append("铰链杯孔")
    if len(groups) >= 2:
        return _quality_item("孔位标注", "ok", value="、".join(groups),
                             detail="读到孔位参数：" + "、".join(groups),
                             advice="参数可读；孔径公差±0.1、左右板对称与孔位归属仍需在 CAD 里核对",
                             source="标准 §3.2")
    if len(groups) == 1:
        return _quality_item("孔位标注", "warn", value="、".join(groups),
                             detail="只读到 %s 一类孔位参数，其他孔型未读到" % groups[0],
                             advice="按 §3.2 补齐排孔/三合一/铰链/层板孔的孔径、孔深、孔距与边距",
                             source="标准 §3.2")
    return _quality_item("孔位标注", "fail", detail="图上有孔位词，但读不到孔径/孔距/孔深等参数",
                         advice="按 §3.2 补成「孔类型+孔径+孔深+孔距/边距」，如「7-Φ5 深13 孔距32」",
                         source="标准 §3.2")


def _bom_field_item(scan):
    t = _text_of(scan)
    if not t.strip():
        return None          # 无文字层由「文字层」那条判，不重复占位
    if not any(k in t for k in ("明细", "编码", "部件名称", "规格", "数量")):
        return None          # 没有明细栏由「明细栏/部件表」那条判，字段完整性无从谈起
    hits = [label for label, keys in _BOM_COLUMNS if any(k in t for k in keys)]
    value = "%d/8 字段" % len(hits)
    missing = [label for label, keys in _BOM_COLUMNS if label not in hits]
    if len(hits) >= 8:
        return _quality_item("明细栏字段", "ok", value=value,
                             detail="序号/编码/名称/数量/单位/规格/材质/备注均读到",
                             advice="字段齐全；编码与板件编号一致、规格写成长×宽×厚即可直接拆件",
                             source="标准 §2.3")
    if len(hits) >= 6:
        return _quality_item("明细栏字段", "warn", value=value,
                             detail="缺字段：" + "、".join(missing),
                             advice="按 §2.3 补齐：" + "、".join(missing),
                             source="标准 §2.3")
    return _quality_item("明细栏字段", "fail", value=value,
                         detail="缺字段：" + "、".join(missing),
                         advice="明细栏至少补到 6 个字段；完整字段为序号/编码、名称、数量、单位、规格、花色/材质、备注",
                         source="标准 §2.3")


def _door_item(scan):
    t = _text_of(scan)
    if not any(k in t for k in ("门板", "柜门", "抽屉")):
        return None      # 图上没有功能件，不是异常
    features = [k for k in ("铰链", "滑轨", "拉手", "开启", "推拉", "JG", "见光板", "导轨", "门缝") if k in t]
    if features:
        return _quality_item("门板/抽屉功能", "ok", value="、".join(features),
                             detail="读到门板/抽屉功能线索：" + "、".join(features),
                             advice="功能词可读；开启方向、五金型号与安装方式仍需按 §3.6 在图上核对",
                             source="标准 §3.6")
    return _quality_item("门板/抽屉功能", "warn", detail="图上有门板/抽屉，但没有读到开启方向或五金型号",
                         advice="按 §3.6 补：平开门开启弧/极限位置与嵌盖关系；推拉门箭头/导轨；抽屉滑轨/抽面规格；拉手型号；JG 见光板",
                         source="标准 §3.6")


def _obstruction_item(scan):
    t = _text_of(scan)
    # 单字「墙/柱」会命中「背墙板/立柱」这类部件名，必须用现场平面类词才判适用
    if not any(k in t for k in ("平面图", "墙体", "踢脚", "插座", "门窗", "梁位", "现场复尺", "现场尺寸")):
        return None      # 非现场平面图，本项不适用
    marks = [k for k in ("H=", "h=", "w=") if k in t]
    if len(marks) >= 2 and any(k in t for k in ("墙", "柱")):
        return _quality_item("障碍物标注", "ok", value="、".join(marks),
                             detail="读到障碍物与 H/h/w 标注线索",
                             advice="标注可读；H/h/w 已覆盖主要障碍物尺寸，可按现场复尺核对垂直度与高差",
                             source="标准 §3.4")
    return _quality_item("障碍物标注", "warn", value="、".join(marks) or "未读到 H/h/w",
                         detail="有现场/平面类文字，但 H/h/w 或墙柱标注不完整",
                         advice="按 §3.4 补 H（房内空高）、h（离地高度）、w（内空挂出距离），不确定处标「待复核」",
                         source="标准 §3.4")


def _material_section_item(scan, probe):
    """§3.5 材质与剖面：有没有材质词 × 图上有没有真的剖面填充（HATCH）。"""
    t = _text_of(scan)
    if not any(k in t for k in ("材质", "刨花板", "实木", "多层", "金属", "玻璃", "镜", "饰面")):
        return None      # 图上就没有材质信息，由「材质标注」那条判
    hatch = int((probe or {}).get("hatch") or 0)
    if not hatch:
        return _quality_item(
            "材质剖面", "warn",
            value="材质词可读 · 剖面填充 0 处",
            detail="图上有材质描述，但整张图没有任何剖面填充（HATCH 0 处）：剖切断面没有材料符号，"
                   "板厚与层结构只能靠文字猜",
            advice="按 §3.5 给剖切断面加材料符号：人造板 45°细实线、金属 ≤2mm 涂黑、玻璃三条平行斜线；"
                   "多层材料用引出线分格，文字顺序与层次一致",
            source="HATCH 实体 × 材质文字")
    # ★ 2026-12-02 用户口径「图案填充类型一样就是对应的材质」：把 pattern 名摊开，
    #   同 pattern 归同一材质 —— 这里只报「图上有哪几种填充、各多少处」，材质名留给映射表。
    _pats = (probe or {}).get("hatch_patterns") or {}
    _pat_txt = ""
    if _pats:
        _rows = sorted(_pats.items(), key=lambda kv: -int(kv[1].get("n") or 0))[:6]
        _pat_txt = "；填充类型：" + "、".join(
            "%s×%d" % (name, int(info.get("n") or 0)) for name, info in _rows)
    return _quality_item(
        "材质剖面", "ok",
        value="材质词可读 · 剖面填充 %d 处" % hatch,
        detail="图上有 %d 处 HATCH 剖面填充，材质与剖面符号都在%s" % (hatch, _pat_txt),
        source="HATCH 实体 × 材质文字")


def _scene_table_item(scan, probe):
    """§4.2 实木/铁架/五金类：出现这类场景时，必须有「编码+表格」且表格含 4 个字段。"""
    t = _text_of(scan)
    if not any(k in t for k in ("铁架", "五金表", "实木板", "铁架床", "床架")):
        return None      # 非此类场景，不适用
    hits = [label for label, keys in _BOM_COLUMNS if any(k in t for k in keys)]
    need = ("名称", "数量", "材质", "规格")
    lacking = [x for x in need if x not in hits]
    if lacking:
        return _quality_item(
            "实木/铁架/五金类", "warn",
            value="表格字段 %d/%d" % (len(hits), len(_BOM_COLUMNS)),
            detail="出现实木/铁架/五金类件，但表格缺 %s：这类件没有尺寸/材质就没法下料" % "、".join(lacking),
            advice="按 §4.2 用「编码+表格」：至少含名称、尺寸、数量、材质四个字段，编码与件名对应",
            source="明细栏文字 × 场景词")
    return _quality_item(
        "实木/铁架/五金类", "ok",
        value="表格字段 %d/%d" % (len(hits), len(_BOM_COLUMNS)),
        detail="实木/铁架/五金类件已走「编码+表格」，名称/尺寸/数量/材质齐全",
        source="明细栏文字 × 场景词")


def _attach_std_meta(group, rule_by_name):
    rule_by_id = {r["id"]: r for r in _STANDARD_RULES}
    for item in group.get("items") or []:
        name = item.get("name")
        rule = rule_by_name.get(name)
        if not rule:
            mapped = _QUALITY_STD_MAP.get(name)
            if mapped:
                std_id, clause, mode = mapped
                rule = dict(rule_by_id.get(std_id) or {})
                rule["id"] = std_id
                rule["clause"] = clause
                rule["check_mode"] = mode
        if not rule:
            continue
        item["std_id"] = rule["id"]
        item["clause"] = rule["clause"]
        item["check_mode"] = rule["check_mode"]
        item["requirement"] = rule.get("requirement") or ""
    return group



def _image_quality(path):
    """位图质量检查：分辨率、按 A3 估算 DPI、Laplacian 边缘方差。"""
    try:
        from PIL import Image, ImageFilter, ImageStat
        with Image.open(path) as im:
            width, height = im.size
            dpi = im.info.get("dpi") if hasattr(im, "info") else None
            gray = im.convert("L")
            contrast = float(ImageStat.Stat(gray).stddev[0])
            edges = gray.filter(ImageFilter.Kernel(
                (3, 3), [0, -1, 0, -1, 4, -1, 0, -1, 0], scale=1, offset=0))
            edge_var = float(ImageStat.Stat(edges).var[0])
        dpi_a3 = min(width / (420.0 / 25.4), height / (297.0 / 25.4))
        if min(width, height) < 700:
            status = "fail"
            advice = "图像短边小于 700px，缩放后线条/文字会糊；请重新导出更高分辨率原图"
        elif dpi_a3 < 110 or edge_var < 25:
            status = "warn"
            advice = "按 A3 估算清晰度偏低；建议导出/扫描 ≥150dpi，并核对尺寸文字"
        else:
            status = "ok"
            advice = "分辨率与边缘清晰度达到检查阈值；位图仍无法验证矢量轮廓闭合"
        dpi_text = f"{dpi[0]:.0f}×{dpi[1]:.0f}" if isinstance(dpi, (list, tuple)) and len(dpi) >= 2 else "未声明"
        return {
            "status": status,
            "width": width,
            "height": height,
            "dpi": dpi_text,
            "dpi_a3": round(dpi_a3, 1),
            "contrast": round(contrast, 1),
            "edge_variance": round(edge_var, 1),
            "summary": f"{width}×{height}px · 按A3约 {dpi_a3:.0f}dpi · 边缘方差 {edge_var:.0f}",
            "advice": advice,
        }
    except Exception as error:  # noqa: BLE001 -- image quality is optional evidence
        return {"status": "na", "summary": "", "advice": f"图像质量检查未完成：{type(error).__name__}"}


def _group_status(items):
    if any(item["status"] == "fail" for item in items):
        return "fail"
    if any(item["status"] == "warn" for item in items):
        return "warn"
    if any(item["status"] == "ok" for item in items):
        return "ok"
    if any(item["status"] == "manual" for item in items):
        return "manual"
    return "na"


def _conclusion_status(items):
    statuses = [item["status"] for item in items if item]
    assessed = [s for s in statuses if s not in ("na", "manual")]
    if assessed:
        rank = {"na": 0, "ok": 1, "warn": 2, "fail": 3}
        return max(assessed, key=lambda s: rank.get(s, 0))
    if any(s == "manual" for s in statuses):
        return "manual"
    return "na"


def _conclusion(name, items, ok_detail=""):
    items = [item for item in items if item]
    status = _conclusion_status(items)
    labels = {"ok": "通过", "warn": "需修正", "fail": "不符合",
              "na": "无法检查", "manual": "人工核对"}
    if status == "ok":
        detail = ok_detail or "；".join(filter(None, [item.get("value") or item.get("detail") for item in items]))
    else:
        parts = []
        for item in items:
            if item["status"] == "ok":
                continue
            raw = (item.get("detail") if item["status"] == "manual" else "") \
                or item.get("value") or item.get("advice") or item.get("detail") or item["name"]
            raw = str(raw).split("——")[0].strip()
            if raw:
                parts.append(f"{item['name']}：{raw[:64]}")
        detail = "；".join(parts) or "本次未检查到可判断的证据"
    if len(detail) > 160:
        detail = detail[:157] + "…"
    return {"name": name, "status": status, "label": labels[status], "detail": detail}



def _enrich_geometry_items(items, rep):
    """把「尺寸标注 / 尺寸锚定」的泛泛提示改成能直接动手的具体说明。

    ★ 2026-11-25 用户口径「轮廓和尺寸那里不明确直接写出来，而不是我自己去猜那里有问题」：
      旧文案是「缺尺寸标注 → 误差大」「尺寸锚定具信号时仍偏弱」——既没说是哪些板件受影响，
      也没说下一步改什么。这里把「影响范围（多少件板件、误差量级）+ 具体动作」写进同一条。
    """
    comp = rep.get("components") or {}
    summary = comp.get("summary") or {}
    total = int(summary.get("total") or 0)
    boards = int(summary.get("boards") or 0)
    for item in items:
        if not item:
            continue
        nm = item.get("name")
        st = item.get("status")
        if nm == "尺寸标注" and st != "ok":
            item["detail"] = (
                "图上没有读到可用的尺寸标注（DIMENSION / ∅.. / R.. / mm 文本一条都没有）；"
                "本次候选板件 %d 件（板材 %d 件），规格只能按轮廓包围盒估算，"
                "误差随线宽与轮廓外扩约 ±1~3mm" % (total, boards) if total else
                "图上没有读到可用的尺寸标注，板件规格只能按轮廓包围盒估算，误差约 ±1~3mm")
            item["advice"] = (
                "要精确尺寸只有两条路：① 在 CAD 里给每块板加 DIMENSION（长×宽×厚）；"
                "② 在明细栏或图面写「长×宽×厚」文本。两条都做不到，就在 ③ 页逐件核对规格")
        elif nm == "尺寸标注" and st == "ok":
            item["advice"] = item.get("advice") or \
                "尺寸标注可读；解析时按「标注端点落在轮廓上」逐件绑定，绑不上的行会回落包围盒"
        elif nm == "尺寸锚定":
            item["detail"] = (
                "这项只验证「图上同时有尺寸、也有轮廓」，没有逐件验证『哪条尺寸属于哪块板』；"
                "解析时按坐标就近绑定，绑不上的板件规格回落包围盒估算")
            item["advice"] = (
                "③ 页逐件核对规格，重点看带「待补 / 包围盒估算」标记的行；"
                "要根治就在 CAD 里把尺寸标注贴到对应板件轮廓上，再重新解析")
    return items


def _quality_group(key, name, sub, weight, items):
    # ★ 2026-11-26 用户口径：只保留程序能判定的项（ok/warn/fail）；
    #   「无法检查」「人工核对」一律不进报告 —— 查不出来的东西放上来没有价值。
    items = [item for item in items if item and item.get("status") in _QUALITY_SCORE]
    status = _group_status(items)
    assessable = [item for item in items if item["status"] in _QUALITY_SCORE]
    score = round(sum(_QUALITY_SCORE[item["status"]] for item in assessable) / len(assessable)) if assessable else None
    counts = {s: sum(1 for item in items if item["status"] == s) for s in ("ok", "warn", "fail")}
    return {
        "key": key, "name": name, "sub": sub, "weight": weight,
        "status": status, "label": _QUALITY_STATUS_LABEL[status],
        "score": score, "counts": counts, "items": items,
    }


def _build_quality_report(rep, scan):
    semantic = rep.get("semantic") or []
    img = rep.get("image_quality") or {}
    is_image = str(rep.get("ext") or "").lower() in EXT_IMAGE
    # ★ 2026-11-26：图面事实探测（线型/线宽/字高/端点吸附/弧圆/剖面），
    #   由 preflight() 写进 details["std_probe"]；没有就退化成「不输出该条」。
    probe = (rep.get("details") or {}).get("std_probe") or {}

    standard = [
        _semantic_item(semantic, "图纸名称", ("图纸名称",), "标题栏"),
        _title_block_item(scan, rep),
        _scale_item(scan),
        _semantic_item(semantic, "单位声明", (), "图面"),
        # 2026-11-26 用户口径「线型、线宽不需要理，原样提取就行了」：
        #   B04 图线型式 / B05 图线线宽 退出自动判定，不再给 warn/ok 结论；
        #   原始统计照旧提取在 details["std_probe"]（linetype / lineweight），要看就读原值。
        _font_item(probe),
        _layer_item(rep),
    ]
    if is_image:
        standard.append(_quality_item("文件形式", "warn", detail="位图图纸，无矢量图框/标题栏",
                                      advice="如需检查图框/标题栏/图号，请补传 DXF/DWG/矢量 PDF"))

    geometry = [_three_view_item(rep)]
    # ★ 2026-11-30（用户口径「不需要检查缺口」）：轮廓闭合/断点检查退出体检评分。
    #   矢量/几何结果仍由检查阶段的 analyze 产出，供解析直接复用；不再在体检报告里
    #   把「断头/缺口」当不合格项催用户改图。
    geometry.extend([
        _datum_item(probe),
        _semantic_item(semantic, "尺寸标注", (), "图面"),
        _dimension_layout_item(probe),
        _hole_item(scan, rep),
        _special_shape_item(scan, probe),
    ])
    # 尺寸两项写具体：影响多少件、误差量级、下一步改哪里（见函数注释）
    geometry = _enrich_geometry_items(geometry, rep)

    clarity = [
        _text_layer_item(rep, scan),
        _semantic_item(semantic, "明细栏/部件表", (), "图面"),
        _bom_field_item(scan),
        _semantic_item(semantic, "数量线索", (), "图面"),
        _semantic_item(semantic, "构件名称", (), "图面"),
        _semantic_item(semantic, "材质标注", (), "图面"),
        _material_section_item(scan, probe),
        _semantic_item(semantic, "技术要求/工艺", (), "图面"),
        _door_item(scan),
        _obstruction_item(scan),
        _scene_table_item(scan, probe),
        _dimension_consistency_item(rep),
    ]
    if is_image:
        clarity.extend([
            _quality_item("图像清晰度", img.get("status") or "na",
                          value=img.get("summary") or "",
                          detail="按图像像素与边缘方差评估；不代表每个尺寸都能 OCR 出来",
                          advice=img.get("advice") or ""),
        ])

    rule_by_name = {r["name"]: r for r in _STANDARD_RULES}
    groups = [
        _attach_std_meta(_quality_group(
            "standard", "图纸规范",
            "图框 / 标题栏 / 图名 / 比例 / 单位 / 图线 / 字体 / 图层",
            0.30, standard), rule_by_name),
        _attach_std_meta(_quality_group(
            "geometry", "视图与尺寸",
            "三视图 / 尺寸基准与布置 / 孔位 / 异形",
            0.35, geometry), rule_by_name),
        _attach_std_meta(_quality_group(
            "clarity", "明细与工艺",
            "文字层 / 明细栏 / 编号 / 材质 / 技术要求 / 门板抽屉 / 障碍物",
            0.35, clarity), rule_by_name),
    ]
    groups = [g for g in groups if g["items"]]        # 一条都没判出来的组直接不显示
    assessed = [g for g in groups if g["score"] is not None]
    score = round(sum(g["score"] * g["weight"] for g in assessed) / sum(g["weight"] for g in assessed)) if assessed else None
    summary = {s: sum(g["counts"][s] for g in groups) for s in ("ok", "warn", "fail")}
    if any(g["status"] == "fail" for g in groups):
        # 有不符合项时分数不冒充“合格”：低于 60，和“需修正”结论一致。
        if score is not None:
            score = min(score, 59)
        status, label = "fail", "需修正"
    elif any(g["status"] == "warn" for g in groups):
        status, label = "warn", "可解析，需修正"
    elif assessed:
        status, label = "ok", "规范"
    else:
        status, label = "na", "无可判定项"

    def pick(group_key, name):
        for group in groups:
            if group["key"] != group_key:
                continue
            for item in group["items"]:
                if item["name"] == name:
                    return item
        return None

    # 给原型版「体检结论」用的 6 条高层结论；详细项仍在 groups 里。
    # 前端只渲染这个数组，不在 JS 里做状态合并。
    read_issues = [w for w in (rep.get("warnings") or [])
                   if ("读取" in w or "损坏" in w or "转出" in w or "字符" in w)]
    file_status = "fail" if rep.get("blockers") else ("warn" if read_issues else "ok")
    if file_status == "fail":
        file_detail = "；".join(rep.get("blockers")[:1])
    elif file_status == "warn":
        file_detail = "；".join(read_issues[:1])
    else:
        file_detail = "文件结构、图层与文字读取未发现阻断"
    conclusion = [
        {"name": "文件完整性", "status": file_status, "label": {"ok": "通过", "warn": "需修正", "fail": "不符合"}[file_status],
         "detail": file_detail},
        _conclusion("图框 / 标题栏", [pick("standard", "图框/标题栏"),
                                    pick("standard", "图纸名称")],
                    "图框、标题栏、图名可读取"),
        _conclusion("视图与尺寸", [pick("geometry", "三视图"),
                                 pick("geometry", "尺寸标注"),
                                 pick("geometry", "尺寸锚定"),
                                 pick("geometry", "孔位标注"),
                                 pick("clarity", "标注一致性")],
                    "三视图齐备，尺寸与孔位信号可读取"),
        _conclusion("明细 / 部件", [pick("clarity", "明细栏/部件表"),
                                  pick("clarity", "明细栏字段"),
                                  pick("clarity", "数量线索"),
                                  pick("clarity", "构件名称")],
                    "明细栏、字段、数量与构件名称可读取"),
        _conclusion("数据清晰", [pick("clarity", "文字层"),
                               pick("clarity", "图像清晰度")],
                    "文字层可读，未发现明显标注冲突"),
        _conclusion("工艺规范", [pick("clarity", "材质标注"),
                               pick("clarity", "技术要求/工艺"),
                               pick("clarity", "门板/抽屉功能"),
                               pick("clarity", "障碍物标注")],
                    "材质、技术要求与功能标注可读取"),
    ]
    # ★ 2026-11-26：三维实体单独成一条结论 —— 这类图纸预览会只剩图框，
    #   BOM 也提不出部件；必须告诉用户“不是识别坏了，是 3DSOLID 不支持”。
    _solid3d = int((rep.get("details") or {}).get("solid3d") or 0)
    if _solid3d:
        conclusion.insert(1, {
            "name": "三维实体",
            "status": "fail",
            "label": "不支持",
            "detail": ("检测到 %d 个三维实体（3DSOLID/REGION/BODY）。当前解析链只支持"
                       "二维线/多段线，三维实体不参与出图与 BOM 提取；"
                       "请在 CAD 里用 FLATSHOT 或「三维转二维」导出二维三视图后再上传。"
                       % _solid3d),
        })
    # ★ 2026-11-26：高层结论同样只留能判定的（na = 没有可判定项，不展示）
    conclusion = [c for c in conclusion if c.get("status") in ("ok", "warn", "fail")]
    # ★ 2026-11-26（用户实报「下面已经有产品身份了，上面还是空的」）：
    #   顶部「产品身份」卡在 AI 解析前一直显示「待解析」，但图名/图号其实已经
    #   从图面读出来了（就在「图纸规范」组里，带 evidence）。这里把已读到的身份
    #   证据单独拎成 identity，前端只渲染 text，不再自己拼字符串。
    name_item = pick("standard", "图纸名称") or {}
    code_item = pick("standard", "图号") or {}
    name_val = str(name_item.get("value") or "").strip()
    code_val = str(code_item.get("value") or "").strip()
    identity_text = name_val
    if name_val and name_item.get("status") != "ok":
        identity_text += " · 待核对"
    identity = {
        "name": name_val,
        "code": code_val,
        "name_status": name_item.get("status") or "",
        "code_status": code_item.get("status") or "",
        "source": name_item.get("source") or "",
        # 空串 = 图面没读到图名，交给前端显示「待解析」
        "text": identity_text,
    }
    attached = {item.get("std_id") for group in groups for item in group.get("items") or [] if item.get("std_id")}
    return {
        "status": status, "label": label, "score": score,
        "summary": summary, "groups": groups, "conclusion": conclusion,
        "identity": identity,
        "standard": {
            **_STANDARD_META,
            "rule_count": len(_STANDARD_RULES),
            "attached_count": len(attached),
            "auto_count": len(attached),        # 挂到页面上的每一条都是程序算出来的
            "partial_count": 0,
            "manual_count": 0,
            "listed_count": sum(len(g["items"]) for g in groups),
        },
        "note": "按《CAD绘图标准与规范 20261123_V1.0》抽取；只列程序能判定的条款 —— "
                "线型 / 线宽 / 字高 / 图层 / 尺寸端点吸附 / 标注叠标 / 圆弧圆标注 / 剖面填充 / 明细字段，"
                "每条都带可核对的数量证据。读不到证据的条款不再显示，也不拿「人工核对」占位。"
                "评分只做制图质量提示，不替代正式几何校验。",
    }


def preflight(path, unit="auto", mode="vlm", doc=None):
    """体检一份图纸。返回 dict，绝不抛异常（出错也当成一条 blocker 报告出来）。

    doc= —— 调用方已经解析好的 ezdxf 文档（同一请求内做完整体检 + 出图时复用，
    避免体检与出图各 readfile 一次）。只读使用；内容指纹相同的体检报告会命中缓存。
    """
    rep = {
        "ok": True, "path": path or "", "file": "", "ext": "", "size_mb": 0,
        "mode": mode, "unit": unit,
        "blockers": [], "warnings": [], "hints": [],
        "details": {}, "semantic": [],
        "components": components.unavailable("文件尚未读取；无法评估板件和五金"),
    }
    try:
        if not path or not os.path.isfile(path):
            rep["ok"] = False
            rep["blockers"].append("文件不存在或路径无效 —— 请先在首页上传图纸")
            return rep

        # ★ 2026-12-01（A12 实测）：调用方已经传 doc 时也先查磁盘/内存缓存——
        #   旧条件 `doc is None` 让「体检+出图同请求」每次都重跑全量体检（A12 多 ~40s）。
        #   doc 只是省一次 readfile，不是缓存失效条件。
        _pf_ck = _cache_key(path, unit, mode)
        if _pf_ck:
            with _PREFLIGHT_CACHE_LOCK:
                _pf_hit = _PREFLIGHT_CACHE.get(_pf_ck)
            if _pf_hit is None:
                _pf_hit = _disk_get(_pf_ck)
                if _pf_hit is not None:
                    with _PREFLIGHT_CACHE_LOCK:
                        _PREFLIGHT_CACHE[_pf_ck] = copy.deepcopy(_pf_hit)
            if _pf_hit is not None:
                rep = copy.deepcopy(_pf_hit)
                rep["path"] = path
                rep["file"] = os.path.basename(path)
                rep["ext"] = os.path.splitext(path)[1].lower()
                rep["size_mb"] = _mb(path)
                return rep

        ext = os.path.splitext(path)[1].lower()
        rep["file"] = os.path.basename(path)
        rep["ext"] = ext
        size = _mb(path)
        rep["size_mb"] = size

        # 语义信号采集容器：供 analyze_semantic 逐项判断属性是否具备。
        # 各格式分支负责填充；None 表示该格式下无法判断（标 na）。
        scan = {"text": "", "has_text_layer": None, "has_vector": None,
                "has_dim_entity": None, "has_block": None,
                "has_attrib": None, "has_closed_poly": None,
                # 2026-10-29：标题栏字段的「值」证据（图号/图名）与栏目名出现记录
                "fields": {}, "labels_seen": {}}

        # —— 1. 体积 ——
        if size > MAX_MB:
            rep["ok"] = False
            rep["blockers"].append(f"文件 {size} MB 超过 {MAX_MB} MB 上限 —— 请压缩或分页后再传")

        # —— 2. 扩展名 ——
        if ext in EXT_IMAGE:
            # 2026-11-24：图片是正式「以图识别 BOM」入口，不再把「位图不能抽矢量」
            # 当成不能解析的硬伤。这里改为按产品口径做图像质量检查：分辨率、清晰度、
            # 文字/尺寸可读性；同时明确说明位图无法验证矢量轮廓闭合，避免误报。
            rep["ok"] = True
            rep["warnings"].append(
                "位图图纸：以像素识别 BOM；无法验证矢量轮廓是否闭合，轮廓与尺寸需人工核对")
            rep["image_quality"] = _image_quality(path)
            rep["components"] = components.unavailable(
                "位图只有像素；本次不评估板件/五金，识别结果需在 ③ 页核对")
            rep["quality"] = _build_quality_report(rep, {})
            return rep
        if ext not in EXT_ALL:
            rep["ok"] = False
            rep["blockers"].append(
                f"不支持的格式 {ext} —— 支持：PDF / DWG / DXF / STEP / STP / STL / IGS / IGES")
            rep["components"] = components.unavailable(
                f"格式 {ext or '（无扩展名）'} 不在板件/五金检查范围")
            return rep

        conv = find_dwg_converters()
        rep["details"]["converters"] = conv

        # —— 3. DWG：必须有转码器 ——
        if ext == ".dwg":
            if not (conv["libredwg"] or conv["oda"] or conv["ezdxf"]):
                rep["ok"] = False
                rep["blockers"].append(
                    "DWG 是二进制，本机没有任何转码器（LibreDWG / ODA File Converter / ezdxf），"
                    "无法转成矢量 —— 请在 CAD 里另存为 DXF 再上传，或安装 LibreDWG")
                rep["components"] = components.unavailable(
                    "DWG 无可用转码器，未读取实体；本次不评估板件/五金")
            elif not (conv["libredwg"] or conv["oda"]):
                rep["warnings"].append(
                    "未发现 LibreDWG 或 ODA File Converter，只剩 ezdxf 原生读 DWG，"
                    "部分高版本 DWG 可能读不出来 —— 建议另存为 DXF")
            else:
                rep["hints"].append(
                    f"DWG 转码器就绪：{conv['libredwg'] or conv['oda']}")
            if mode == "cad":
                rep["hints"].append(
                    "已选「DWG/DXF 模式识别」：会按 块引用计数 + 封闭轮廓 拆成多个部件，"
                    "配了模型还会再走语义层出构件树")
            # 2026-10-09：local（本地几何）模式已下线，原「DWG 走模式识别」的提示删除。
            # DWG/DXF 现在只有 cad 一条路，不存在"选错模式导致只出 1 个部件"的情况。
            # 2026-10-26：DWG 未转码前读不到文字/属性块，语义项标「待评估」；提示用户转 DXF 后细化。
            # ★ 2026-10-28 修复「明明有图号/明细栏却报缺失」：原实现 DWG 分支**从不采集文字
            #   信号**（scan["text"] 只有 DXF/PDF 分支赋值），analyze_semantic 拿到空文本 →
            #   图号/图名/尺寸/厚度全部误判「缺失」。现在转码器就绪时复用解析链
            #   resolve_dxf()（磁盘级缓存：解析过一次后体检秒回、零重复转换），
            #   转出 DXF 后走与 DXF 分支同一套 _collect_dxf_signals 采集真实信号。
            if conv["libredwg"] or conv["oda"]:
                _dxf_path = None
                _sem_src = "unreadable"
                try:
                    from backend.cad_dxf import resolve_dxf
                    _dxf_path = resolve_dxf(path)
                except InterruptedError:
                    raise
                except Exception:                          # noqa: BLE001
                    _dxf_path = None
                if _dxf_path and os.path.isfile(_dxf_path):
                    try:
                        from backend.cad_entity_evidence import read_document
                        _doc2 = doc if doc is not None else read_document(_dxf_path)
                        _ents2 = list(_doc2.modelspace())
                        # ★ 2026-11-26：三维实体（3DSOLID/REGION/BODY）当前解析链不支持，
                        #   必须单独点名，否则预览只剩图框、BOM 空白，用户会误以为“识别坏了”。
                        _solid3d = sum(
                            1 for _e in _ents2
                            if _e.dxftype() in ("3DSOLID", "REGION", "BODY", "SURFACE")
                        )
                        rep["details"]["solid3d"] = _solid3d
                        if _solid3d:
                            rep["warnings"].append(
                                "检测到 %d 个三维实体（3DSOLID/REGION/BODY）：当前解析链只支持"
                                "二维线/多段线，三维实体不参与出图与 BOM 提取。"
                                "请在 CAD 里用 FLATSHOT 或「三维转二维」导出二维三视图后再上传。"
                                % _solid3d)
                        _t2, _f2 = _collect_dxf_signals(_ents2)
                        scan["text"] = _t2
                        scan["has_dim_entity"] = _f2["dim"]
                        scan["has_block"] = _f2["block"]
                        scan["has_attrib"] = _f2["attrib"]
                        scan["has_closed_poly"] = _f2["closed"]
                        scan["has_text_layer"] = bool(_t2.strip())
                        scan["has_vector"] = True
                        scan["fields"] = _f2.get("fields") or {}
                        scan["labels_seen"] = _f2.get("labels_seen") or {}
                        scan["text_records"] = _f2.get("text_records")
                        scan["attrib_pairs"] = _f2.get("attrib_pairs")
                        _sem_src = "dxf-converted"
                        rep["details"]["entities"] = len(_ents2)
                        # ★ 2026-11-26：图面事实探测（线型/线宽/字高/端点吸附/弧圆/剖面）
                        rep["details"]["std_probe"] = _probe_draft(_doc2, _ents2)
                        rep["components"], _kinds = components.inspect_dxf(
                            _doc2, path, layer_is_aux=_layer_is_aux)
                        _merge_component_evidence(scan, rep["components"])
                        for message in getattr(_doc2, "_cad_reader_warnings", []):
                            rep["warnings"].append("DWG 转出 DXF 的读取警告：" + message)
                        rep["details"]["expanded_entity_types"] = _kinds
                    except Exception as _e2:               # noqa: BLE001
                        _sem_src = "error:%s" % type(_e2).__name__
                        rep["components"] = components.unavailable(
                            "DWG 转出 DXF 后读取失败（%s）；本次不评估板件/五金"
                            % type(_e2).__name__)
                else:
                    rep["components"] = components.unavailable(
                        "DWG 未能转出可读 DXF（转码失败或超时）；本次不评估板件/五金")
                rep["details"]["semantic_source"] = _sem_src
                if _sem_src == "dxf-converted":
                    rep["hints"].append(
                        "已自动转 DXF 读取文字/属性块（含块内标题栏与明细栏），语义理解补全度为真实读数")
                else:
                    rep["hints"].append(
                        "DWG 未能转出 DXF（转码失败或超时），「语义理解补全度」文字项标为待评估 —— "
                        "建议在 CAD 里另存为 DXF 后重新体检")

        # —— 4. DXF：要真矢量 + 图层别踩黑名单 ——
        if ext == ".dxf":
            try:
                from backend.cad_entity_evidence import read_document
                doc = doc if doc is not None else read_document(path)
                for message in getattr(doc, "_cad_reader_warnings", []):
                    rep["warnings"].append("DXF 读取警告：" + message)
                msp = doc.modelspace()
                ents = list(msp)
                rep["details"]["entities"] = len(ents)
                # ★ 2026-11-26：三维实体不可解析，必须在体检结论里点名（见 DWG 分支同口径）。
                _solid3d = sum(
                    1 for _e in ents
                    if _e.dxftype() in ("3DSOLID", "REGION", "BODY", "SURFACE")
                )
                rep["details"]["solid3d"] = _solid3d
                if _solid3d:
                    rep["warnings"].append(
                        "检测到 %d 个三维实体（3DSOLID/REGION/BODY）：当前解析链只支持"
                        "二维线/多段线，三维实体不参与出图与 BOM 提取。"
                        "请在 CAD 里用 FLATSHOT 或「三维转二维」导出二维三视图后再上传。"
                        % _solid3d)
                if not ents:
                    rep["ok"] = False
                    rep["blockers"].append("DXF 里没有任何实体 —— 空图或图元都在图纸空间之外的布局里")
                    rep["components"] = components.unavailable(
                        "DXF 模型空间没有实体；本次不评估板件/五金")
                else:
                    layers_seen, aux_only = {}, True
                    for e in ents:
                        ln = e.dxf.get("layer", "0") if e.dxf.hasattr("layer") else "0"
                        layers_seen[ln] = layers_seen.get(ln, 0) + 1
                        if not _layer_is_aux(ln):
                            aux_only = False
                    rep["details"]["layers"] = layers_seen
                    # ★ 2026-11-26：图面事实探测（线型/线宽/字高/端点吸附/弧圆/剖面）
                    rep["details"]["std_probe"] = _probe_draft(doc, ents)
                    # —— 语义信号采集（供「语义理解补全度」体检）——
                    _dxf_text, _dxf_flags = _collect_dxf_signals(ents)
                    scan["text"] = _dxf_text
                    scan["has_dim_entity"] = _dxf_flags["dim"]
                    scan["has_block"] = _dxf_flags["block"]
                    scan["has_attrib"] = _dxf_flags["attrib"]
                    scan["has_closed_poly"] = _dxf_flags["closed"]
                    scan["has_text_layer"] = bool(_dxf_text.strip())
                    scan["has_vector"] = True
                    scan["fields"] = _dxf_flags.get("fields") or {}
                    scan["labels_seen"] = _dxf_flags.get("labels_seen") or {}
                    scan["text_records"] = _dxf_flags.get("text_records")
                    scan["attrib_pairs"] = _dxf_flags.get("attrib_pairs")
                    rep["components"], _kinds = components.inspect_dxf(
                        doc, path, layer_is_aux=_layer_is_aux)
                    _merge_component_evidence(scan, rep["components"])
                    rep["details"]["expanded_entity_types"] = _kinds
                    if aux_only:
                        rep["ok"] = False
                        rep["blockers"].append(
                            "所有图元都画在辅助类图层上（"
                            + "、".join(sorted(layers_seen))
                            + "），会被当成辅助线整层过滤掉 —— 请把部件轮廓画到正式图层")
                    kinds = set(_kinds) | {e.dxftype() for e in ents}
                    rep["details"]["entity_types"] = sorted(kinds)
                    if not (kinds & {"LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "SPLINE"}):
                        rep["warnings"].append(
                            "没有可用于计算长度/面积的线类实体（只有 "
                            + "、".join(sorted(kinds)) + "） —— 量算可能得不到结果")
                if mode == "cad":
                    rep["hints"].append(
                        "已选「DWG/DXF 模式识别」：共 "
                        f"{len(rep['details'].get('layers', {}))} 个图层参与，"
                        "建议把重复的件做成块(Block)，系统直接按块引用次数算数量")
                # 2026-10-09：local 模式已下线，其 DXF 提示一并删除
            except Exception as e:                             # noqa: BLE001
                rep["ok"] = False
                rep["blockers"].append(f"DXF 读取失败（{type(e).__name__}: {str(e)[:120]}）")
                rep["components"] = components.unavailable(
                    f"DXF 读取失败（{type(e).__name__}）；本次不评估板件/五金")

        # —— 5. PDF：矢量 / 文字层 / 比例尺 / 版式 ——
        if ext == ".pdf":
            try:
                import pymupdf as fitz
            except Exception as e:                             # noqa: BLE001
                rep["ok"] = False
                rep["blockers"].append(f"PyMuPDF 不可用（{type(e).__name__}），读不了 PDF")
                rep["components"] = components.unavailable(
                    "PDF 读取组件（PyMuPDF）不可用；本次不评估板件/五金")
                return rep
            try:
                doc = fitz.open(path)
                n = len(doc)
                pages, no_text, no_vec, texts = [], [], [], []
                pdf_paths = {"paths": 0, "closed": 0, "open": 0}
                component_texts = []
                component_text_limit = False
                for i in range(n):
                    t = doc[i].get_text("text") or ""
                    d = doc[i].get_drawings() or []
                    for _drawing in d:
                        try:
                            pdf_paths["paths"] += 1
                            if _drawing.get("closePath"):
                                pdf_paths["closed"] += 1
                            else:
                                pdf_paths["open"] += 1
                        except (AttributeError, TypeError):
                            continue
                    texts.append(t)
                    for block in doc[i].get_text("blocks"):
                        if len(block) > 6 and block[6] == 0:
                            if len(component_texts) < components.MAX_TEXTS:
                                component_texts.append({"text": block[4], "pos": [block[0], block[1]],
                                                        "layout": f"PDF第{i + 1}页", "source_file": path})
                            else:
                                component_text_limit = True
                    pages.append({"page": i + 1, "chars": len(t.strip()),
                                  "drawings": len(d)})
                    if len(t.strip()) < 30:
                        no_text.append(i + 1)
                    if not d:
                        no_vec.append(i + 1)
                doc.close()
                rep["details"]["pages"] = pages
                rep["details"]["pages_no_text"] = no_text
                rep["details"]["pages_no_vector"] = no_vec
                rep["details"]["pdf_paths"] = pdf_paths
                rep["components"] = components.inspect_components(
                    component_texts, issues=[{"code": "pdf_text_only", "message":
                    "PDF 按文字块检查；位置为页面坐标，未关联矢量轮廓或 OCR"}])
                if component_text_limit:
                    rep["components"]["issues"].append({"code": "text_limit", "message":
                        f"PDF 文字块达到 {components.MAX_TEXTS} 条上限，剩余标注未检查"})
                if not component_texts:
                    rep["components"] = components.unavailable("PDF 无可读文字块；本次未运行 OCR")
                # ★ 2026-11-26（用户实报「PDF 没识别出来数据」）：
                #   `_fields_from_lines` 只认「同一行 标签:值」，而家具标题栏常是
                #   「PRODUCT NAME / 产品名称: / B12217-CP-15」三行错位，图号/图名/规格全空。
                #   这里用矢量事实的标题栏兜底（已按邻近文本+产品编号抽取），只补空值。
                try:
                    from backend.pdf_vector_facts import cached_facts, extract_facts
                    _pf = cached_facts(path)
                    if not _pf and (not no_text or len(no_text) < n):
                        _pf = extract_facts(path, log=[], use_cache=True)
                    _pt = (_pf or {}).get("title") or {}
                    _syn = []
                    for _lab, _key in (("图号", "drawing_no"), ("产品名称", "name"),
                                       ("图名", "part_name"), ("产品规格", "spec"),
                                       ("材料", "material")):
                        _val = str(_pt.get(_key) or "").strip()
                        if _val:
                            _syn.append(f"{_lab}：{_val}")
                    if _syn:
                        texts.append("\n".join(_syn))
                        rep["details"]["pdf_title_facts"] = _pt
                except Exception as _e_tf:                     # noqa: BLE001
                    rep["details"]["pdf_title_facts_error"] = f"{type(_e_tf).__name__}: {str(_e_tf)[:100]}"
                all_text = "\n".join(texts)
                # —— 语义信号采集（供「语义理解补全度」体检）——
                scan["text"] = all_text
                scan["has_text_layer"] = not (no_text and len(no_text) == n)
                scan["has_vector"] = not (no_vec and len(no_vec) == n)
                scan["has_dim_entity"] = bool(DIM_PAT.search(all_text))
                # PDF 的块/属性块信息需转矢量后评估，这里先留 None（待评估）
                # 2026-10-29：图号/图名按「同一行有没有值」判 —— PDF 抽文字按行给，
                # 标题栏「图号：X」通常就在同一行；只有栏目名没有值 → 记 labels_seen 不记 fields
                _pdf_f, _pdf_ls = _fields_from_lines(
                    [ln for chunk in texts for ln in str(chunk).split("\n")])
                scan["fields"] = _pdf_f
                scan["labels_seen"] = _pdf_ls

                if no_text and len(no_text) == n:
                    rep["ok"] = False
                    rep["blockers"].append(
                        "每一页都没有文字层（扫描件/位图 PDF）—— 标题栏与明细栏全读不到，"
                        "必须先做 OCR 或改传矢量 PDF")
                elif no_text:
                    rep["warnings"].append(
                        f"第 {no_text} 页没有文字层 —— 会走 OCR 兜底；若本机没装 OCR，这些页读不到文字")
                if no_vec and len(no_vec) == n:
                    rep["warnings"].append(
                        "全篇抽不到矢量图元 —— 尺寸只能靠 OCR/纯文本，量算精度会明显下降")
                elif no_vec:
                    rep["warnings"].append(f"第 {no_vec} 页抽不到矢量图元 —— 该页量算可能为空")

                if not DIM_PAT.search(all_text):
                    rep["warnings"].append(
                        "文本里找不到尺寸标注（如 ∅8.2 / R5 / 25×12.5 / 2709mm）—— "
                        "pt→mm 比例尺无法校准，尺寸会落到防呆缺口")
                if mode == "vlm":
                    hits = [k for k in BOM_KW if k in all_text]
                    rep["details"]["bom_keywords"] = hits
                    if not hits:
                        rep["warnings"].append(
                            "没找到明细栏特征词（明细/序号/代号/名称/数量/材料）—— "
                            "VLM 模式只认明细栏里的行，没有明细栏时部件与数量都不可靠")
                    else:
                        rep["hints"].append("明细栏特征词命中：" + "、".join(hits[:6]))
                if unit in (None, "", "auto") and not UNIT_PAT.search(all_text):
                    rep["warnings"].append(
                        "图面里读不到单位（mm/cm/m）—— 请在首页「图纸单位」里手动指定，"
                        "否则尺寸可能整体差一个量级")
            except Exception as e:                             # noqa: BLE001
                rep["ok"] = False
                rep["blockers"].append(f"PDF 打开失败（{type(e).__name__}: {str(e)[:120]}）")
                rep["components"] = components.unavailable(
                    f"PDF 打开失败（{type(e).__name__}）；本次不评估板件/五金")

        # —— 6. 通用软提示 ——
        if ext in (".step", ".stp", ".stl", ".igs", ".iges"):
            rep["components"] = components.unavailable(
                "三维文件可交正式解析链处理；本体检尚未读取实体属性、装配树或网格语义")
            rep["warnings"].append("三维文件本次仅通过格式检查，尚未验证模型能否打开及板件/五金身份")
        if ext in (".dwg", ".dxf") and mode == "vlm":
            rep["warnings"].append(
                "DWG/DXF 建议选择「DWG/DXF 模式识别」；体检标注结果不代替正式解析")

        # 快路（fast_paper）只有纸张清单、没有逐字 scan["text"]；图种不能因此判 unknown。
        # cadrender 取文字是秒级，不触发 122MB DXF 全量 readfile。
        if not str(scan.get("text") or "").strip() and ext in (".dwg", ".dxf") and path:
            try:
                from backend.cad_drawing_family import texts_from_cad
                _fast_texts = texts_from_cad(path)
                if _fast_texts:
                    scan["text"] = "\n".join(_fast_texts)
            except Exception as _e_ft:                        # noqa: BLE001
                rep["details"]["fast_text_error"] = f"{type(_e_ft).__name__}: {str(_e_ft)[:100]}"

        # —— 6.4 图种/域路由（2026-12-01）——
        # A12 是建筑立面 mock-up，旧链路按「有标题栏+立面/剖面/平面」判 product，
        # 继续走家具 BOM 会得到 0 行。先把图种放进报告，后续解析/人工确认据此分流；
        # 家具三视图检查只对 furniture 域生效，建筑立面不要求「侧视图」。
        try:
            from backend.cad_drawing_family import classify_texts as _classify_family
            _meta = {
                "name": (scan.get("fields") or {}).get("name") or "",
                "drawing_no": (scan.get("fields") or {}).get("drawing_no") or "",
                "file": rep.get("file") or "",
            }
            _comp_items = (rep.get("components") or {}).get("items") or []
            _fam = _classify_family(scan.get("text") or "", meta=_meta,
                                   row_count=len(_comp_items))
            rep["details"]["drawing_family"] = _fam
            rep["details"]["data_route"] = _fam.get("data_route")
            rep["details"]["drawing_domain"] = _fam.get("domain")
            rep["details"]["bom_policy"] = _fam.get("bom_policy")
            if _fam.get("domain") == "architecture":
                rep["warnings"].append(
                    "图种判定：%s（%s）—— 建筑立面/剖切/大样，不按家具柜体 BOM 处理；"
                    "应走「%s」"
                    % (_fam.get("family_cn"), _fam.get("domain_cn"),
                       (_fam.get("data_route") or {}).get("label", "")))
            elif _fam.get("family") == "floor_plan":
                rep["warnings"].append(
                    "图种判定：户型/平面图 —— 平面图先取墙线/房间/开口/柜体 footprint，"
                    "不直接生成家具板件 BOM")
        except Exception as _e_fam:                            # noqa: BLE001
            rep["details"]["drawing_family_error"] = f"{type(_e_fam).__name__}: {str(_e_fam)[:100]}"

        # —— 6.5 三视图完整性（2026-11-20，2026-12-02 改为不限制）——
        # 用户口径：图纸不一定每张都有三视图，我们也不限制。缺视图不再是 blocker，
        # 只记 hint —— 真实影响下沉到「单视图来源」置信度上限 0.5 + 人工核对，
        # 不再在体检阶段拦住解析。
        # 明细表图（有 明细/序号/代号）不靠三视图拆单，applicable=False 不提示。
        _views = view_coverage(scan.get("text"))
        rep["details"]["views"] = _views
        _fam_detail = rep["details"].get("drawing_family") or {}
        if _views["applicable"] and _fam_detail.get("domain") != "architecture":
            _miss = _views["missing"]
            _cn = {"front": "正视图(立面)", "side": "侧视图(平面图)", "plan": "俯视图(侧立面)"}
            if _miss:
                rep["hints"].append(
                    "本图未画全三视图（缺 %s）—— 不阻断解析；缺视图的尺寸按单视图/明细栏/标注取，"
                    "相关行标「单视图来源」、置信度上限 0.5，须人工核对"
                    % "、".join(_cn[r] for r in _miss))
            else:
                rep["hints"].append("三视图齐备（立面/侧视/平面），可按轴系规则取封闭尺寸")

        # —— 7. 语义理解补全度（2026-10-26）——
        # 逐项标注模型理解所需属性是否具备，缺了告诉用户补什么。
        # ★ 2026-10-29：把「体检到底读到了什么」也放进 details，方便对着报告排查。
        #   图号假阳性那次，就是因为从外面看不出究竟读到了几条文字、几个属性值。
        rep["details"]["text_chars"] = len(str(scan.get("text") or "").strip())
        rep["details"]["field_probe"] = {
            "fields": scan.get("fields") or {},
            "labels_seen": scan.get("labels_seen") or {},
            "text_records": scan.get("text_records"),
            "attrib_pairs": scan.get("attrib_pairs"),
        }
        try:
            rep["semantic"] = analyze_semantic(scan, mode, rep)
        except Exception as e:                                     # noqa: BLE001
            rep["semantic"] = [{"cat": "增强信号", "name": "语义补全度分析",
                                "key": "semantic", "role": "体检附加分析",
                                "status": "na",
                                "advice": f"语义分析异常：{type(e).__name__}: {str(e)[:120]}"}]

        rep["ok"] = not rep["blockers"]
        rep["quality"] = _build_quality_report(rep, scan)
        if _pf_ck:
            with _PREFLIGHT_CACHE_LOCK:
                _PREFLIGHT_CACHE[_pf_ck] = copy.deepcopy(rep)
                while len(_PREFLIGHT_CACHE) > _PREFLIGHT_CACHE_MAX:
                    _PREFLIGHT_CACHE.pop(next(iter(_PREFLIGHT_CACHE)))
                _disk_put(_pf_ck, rep)
        return rep
    except Exception as e:                                     # noqa: BLE001
        rep["ok"] = False
        rep["blockers"].append(f"体检过程异常：{type(e).__name__}: {str(e)[:160]}")
        return rep


def preflight_text(rep):
    """把体检结果渲染成人话文本（命令行 / 日志用）。"""
    lines = [f"图纸体检：{rep.get('file') or rep.get('path')}（{rep.get('size_mb')} MB）"]
    if rep["ok"]:
        lines.append("✅ 文件基础检查通过；识别完整性以逐项报告为准")
    else:
        lines.append("❌ 不能直接解析，先解决下面的硬伤：")
    for b in rep["blockers"]:
        lines.append("   【硬伤】" + b)
    for w in rep["warnings"]:
        lines.append("   【隐患】" + w)
    for h in rep["hints"]:
        lines.append("   【提示】" + h)
    comp = rep.get("components") or {}
    _vw = (rep.get("details") or {}).get("views") or {}
    if _vw.get("applicable"):
        _names = {"front": "正视(立面)", "side": "侧视(平面图)", "plan": "俯视(侧立面)"}
        lines.append("   【三视图】齐备：" + ("、".join(_names[r] for r in _vw.get("present") or []) or "无")
                     + ("；缺 " + "、".join(_names[r] for r in _vw.get("missing") or [])
                        if _vw.get("missing") else "（三类齐全）"))
    lines.append("   【板件/五金】" + str(comp.get("reason") or "未评估"))
    for item in comp.get("items") or []:
        lines.append("   · %s %s：%s" % (item.get("layout") or "", item["name"], item.get("text") or ""))
        for check in item["checks"]:
            lines.append("     %s %s [%s] %s；%s" % (
                check["rule"], check["label"], check["status"], check["value"], check["reason"]))
    for decl in comp.get("declarations") or []:
        lines.append("   【未归属材质声明】%s（%s）" % (
            decl.get("text") or "", "、".join(decl.get("materials") or []) or "无材质词"))
    miss = [a["name"] for a in rep.get("semantic", []) if a.get("status") == "missing"]
    if miss:
        lines.append("   【语义补全】缺 " + str(len(miss)) + " 项关键属性："
                     + "、".join(miss[:8]) + "（补上可提升模型语义理解）")
    weak = [a["name"] for a in rep.get("semantic", []) if a.get("status") == "weak"]
    if weak:
        lines.append("   【偏弱】" + "、".join(weak)
                     + " 的值是按标签位置邻近猜出来的，读得到但可能串栏，请核一眼")
    # ★ 2026-10-29：把图号/图名实际读到的值回显出来。
    #   旧报告只说「已具备」，用户看到空字段就知道那是假阳性、却看不出体检读到了什么。
    for a in rep.get("semantic", []):
        if a.get("evidence"):
            lines.append("   【读到的值】%s = %s（来源：%s）"
                         % (a.get("name"), a.get("evidence"), a.get("via") or "标题栏"))
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    p = sys.argv[1] if len(sys.argv) > 1 else ""
    print(preflight_text(preflight(p, unit="auto", mode="vlm")))
