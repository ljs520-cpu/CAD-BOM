# -*- coding: utf-8 -*-
"""biz_frame_map —— 图框→产品映射 / 图号识别 / 订单号提取 / 图纸图片目录。

2026-10-20 自 business_logic/biz_bom_pipeline.py 拆出：
_frame_drawing_nos（图号识别主入口，_STD_CODE_RE/_SHEET_FMT_RE/_KIT_* 黑名单与豁免规则）、
_extract_order_no（定位标签→取右侧同水平带文字）、pdf_img_dir_for（解析结果图片目录）、
_frame_no_disk_key（图号缓存键，_FRAMENO_VER 盐）；_frame_nos_disk_path 仅留旧路径供迁移提示。
★ 2026-11-13（用户口径）：_frame_product_map（框内文字图号前缀投票）与 _FRAME_CODE_RE
连同图号投票规则一并删除 —— 图号只走确定性候选 + AI 读图兜底。

2026-10-20 monolith split：正文自 business_logic/biz_bom_pipeline.py 按职责迁出，
门面 biz_bom_pipeline 保留全量同名 re-export，调用方无感。
"""
# 自举：直接 import 本模块（测试/工具）时项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)


import os
import re
from common.vlm_prompt_bits import VISION_FIRST_RULE
def _engine():
    """引擎依赖门面：委托 business_logic.biz_bom_pipeline._engine()。

    注入状态（m）只存在于门面一份（backend.engine_bom._l_bset 注入）；
    子模块不 import 门面顶层，避免 spec_from_file_location 双载时状态分裂。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._engine()


# ============ 0. 常量 / 缓存（单一事实来源：引擎按名导入同一对象）============

_FRAME_PRODUCT_CACHE = {}

_FRAME_NO_CACHE = {}

_ORDER_NO_CACHE = {}


def _drawing_texts(doc, max_depth=16):
    """摊平图纸文字（含块内嵌套 INSERT / DIMENSION 虚拟文字），返回 (x, y, text, h)。

    ★ 2026-11-20（性能）：旧实现 `recursive_decompose(doc.modelspace())` 会把整张图
    的**几何**全部展开。实测本图 1007 个块 → 441,469 个实体，只为取 139 条文字，
    单次 33.6s；本函数只遍历块内的 TEXT/MTEXT/DIMENSION，不展开 LINE/ARC/SPLINE，
    同一张图 0.05s、文字集合逐条一致（含 DIMENSION 的 48 条测量值）。
    调用方：_frame_drawing_nos / _extract_order_no。
    """
    try:
        import ezdxf
    except Exception:                                        # noqa: BLE001
        return []

    _blocks = {}
    _out = []

    def _text_of(e):
        try:
            return str(e.text or '') if e.dxftype() == 'MTEXT' else str(e.dxf.text or '')
        except Exception:                                    # noqa: BLE001
            return ""

    def _height(e):
        try:
            return float(e.dxf.height) or 0.0
        except Exception:                                    # noqa: BLE001
            return 0.0

    def _scan_block(name):
        cached = _blocks.get(name)
        if cached is not None:
            return cached
        blk = doc.blocks.get(name)
        if blk is None:
            _blocks[name] = ([], [])
            return _blocks[name]
        texts, children = [], []
        for e in blk:
            try:
                typ = e.dxftype()
                if typ in ('TEXT', 'MTEXT'):
                    p = e.dxf.insert
                    txt = _text_of(e)
                    if txt:
                        texts.append((float(p.x), float(p.y), txt, _height(e)))
                elif typ == 'DIMENSION':
                    for v in e.virtual_entities():
                        if v.dxftype() in ('TEXT', 'MTEXT'):
                            p = v.dxf.insert
                            txt = _text_of(v)
                            if txt:
                                texts.append((float(p.x), float(p.y), txt, _height(v)))
                elif typ == 'INSERT':
                    children.append((str(e.dxf.name), e.matrix44(), [
                        (float(a.dxf.insert.x), float(a.dxf.insert.y),
                         str(a.dxf.text or ''), _height(a))
                        for a in (e.attribs or []) if str(a.dxf.text or '')]))
            except Exception:                                # noqa: BLE001
                continue
        _blocks[name] = (texts, children)
        return _blocks[name]

    _seen = set()

    def _walk(name, matrix, depth=0):
        if depth > max_depth:
            return
        key = (name, tuple(round(float(v), 6) for v in matrix))
        if key in _seen:
            return
        _seen.add(key)
        texts, children = _scan_block(name)
        for x, y, txt, h in texts:
            p = matrix.transform((x, y, 0))
            _out.append((float(p.x), float(p.y), txt, h))
        for cname, cm, attrs in children:
            # 子 INSERT 的 ATTRIB 坐标在**父块坐标系**，只乘父矩阵；块内容才乘 cm。
            for x, y, txt, h in attrs:
                p = matrix.transform((x, y, 0))
                _out.append((float(p.x), float(p.y), txt, h))
            _walk(cname, matrix @ cm, depth + 1)

    try:
        ms = doc.modelspace()
        for e in ms.query('TEXT MTEXT'):
            p = e.dxf.insert
            txt = _text_of(e)
            if txt:
                _out.append((float(p.x), float(p.y), txt, _height(e)))
        for e in ms.query('DIMENSION'):
            for v in e.virtual_entities():
                if v.dxftype() in ('TEXT', 'MTEXT'):
                    p = v.dxf.insert
                    txt = _text_of(v)
                    if txt:
                        _out.append((float(p.x), float(p.y), txt, _height(v)))
        for ins in ms.query('INSERT'):
            for a in (ins.attribs or []):
                if str(a.dxf.text or ''):
                    _out.append((float(a.dxf.insert.x), float(a.dxf.insert.y),
                                 str(a.dxf.text or ''), _height(a)))
            _walk(str(ins.dxf.name), ins.matrix44())
    except Exception:                                        # noqa: BLE001
        return []
    return _out

# ★ 标准件代号黑名单（2026-10-14 实测）：DIN7991 / GB5781 / ISO4017 这类「标准号+数字」
#   在五金表、明细栏里出现频率极高，形状又完全像图号，不滤会抢走图号命名权。
#   ⚠️ 只卡「代号紧跟数字」的形式（DIN7991），不误伤图号（FBSA2A24001 / GB-1234 形式）。
_STD_CODE_RE = re.compile(r"^(?:DIN|GB|ISO|ANSI|JIS|BS|EN|ASTM|NF|UNI|ASME|QC|JB)\d", re.I)

# ★ 2026-10-19（图号修复）：ISO 图纸幅面代号（A0–A4 / B0–B4，可带 + 表示加长幅面）
#   印在标题栏「图幅 / 图纸幅面 / FORMAT / SIZE」格，绝非图号。硬性排除，避免总装图等
#   框的图号被误判成 "A1"（用户实测 001 (1).dwg：8 个视图聚类帧有 5 个被错标 "A1"）。
#   位置无关：无论图幅代号落在标题栏哪个格，一律排除——这正是用户要的「兼容不同 dwg」。
_SHEET_FMT_RE = re.compile(r"^[AB][0-4]\+?$", re.I)

# 短「部件包号」例外（ZINUS 风格左上角 "A1 1 set"）改为**就近**判定：仅当令牌本身
# 周边真有「论套」数量词才放行。_KIT_NEAR 占帧较长边比例，_KIT_NEAR_MAX 为绝对上限
# （绘制单位各异，光靠比例在大图里会失真，需绝对上限兜底）。
_KIT_NEAR = 0.05
_KIT_NEAR_MAX = 50.0

# 图号识别结果缓存版本盐：识别算法变更（如本次图幅代号黑名单）后必须 +1，
# 否则旧 _frame_nos.json 里焊死的 "A1" 会在重启后继续串号。
# v3（2026-10-29）：新增「整张图纸块」标题命名 —— 帧布局没变但取值规则变了，
#   不 +1 会命中上一版按文字投票算出的假图号（P2390…），改了代码像没改。
# v4（2026-12-01）：标题栏材料规格 x19x2 与图号平票导致窄框无号；过滤尺寸串后必须重算。
_FRAMENO_VER = 4

# 启用条件：本框出现论「套/件」的数量词。部件包才论套，图幅名（A1/A2）周围没有这些词，
#   靠它把误伤挡住。
_KIT_CTX_RE = re.compile(r"\d+\s*(?:set|sets|pcs|pc|ea|套)\b", re.I)

# 图号 token：字母开头、可含 - 分段；再用「数字≥3 且长度≥5」二次过滤，
# 避免把 M11 / A4 / 18mm 之类材料规格、图幅代号当成图号。
_NO_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*")

# ★ 2026-10-14：短「部件包号」（1~3 字母 + 1~2 数字）—— ZINUS 风格图纸把 A1 / A2 / B12
#   写在左上角圆圈里配 "1 set"，它就是业务上的图号，却被「len>=5 且 >=3 位数字」
#   的防噪规则一刀切扔掉（用户反馈「左上角就是图号，为啥识别不到」）。
_KIT_NO_RE = re.compile(r"^[A-Za-z]{1,3}\d{1,2}$")

# 标题栏里订单号的**标签**（实测 A项目图纸.dwg：标签「订单号」与其值是左右相邻的两个文字，
# 值 HTQC20240321000822 全图出现 32 次且唯一）。按形状猜单号极易误伤（合同说明里也有长数字），
# 所以走「定位标签 → 取右侧同一水平带内最近的文字」。
_ORDER_LABEL_RE = re.compile(
    r"(?:订单号|定单号|合同号|生产单号|工单号|指令单号|任务单号|订单编号|"
    r"ORDER\s*NO|PO\s*NO)\s*[:：]?$", re.I)

# ============ 1. 输入 / 业务规则（图框→产品映射 · 图号 · 订单号 · 图纸图片收集）============


# ★ 2026-10-19（性能）：④ AI 读图兜底的临时渲染像素宽上限。
#   实测全清晰度（自适应到 16384px）渲一张 = 16.7s 光栅化 + 29.4s matplotlib 兜底
#   ≈ 49s，只为问模型一句「图号是什么」。4096px 下标题栏文字仍有 ~6px（与主链路
#   1600px 喂图同档可读），渲染降到 ~1-3s。keep_dark 一并传（那张图再暗也是提问对象）。
# ★ 2026-11-13（出图提速）：读一个图号只需要**看得清标题栏**，不需要 4096px 整图。
#   YD108B 实测：1 图框 = 整图 5.5 万实体，_frame_drawing_nos 的「缺图号批量出图」
#   在 px_cap=4096 时耗掉 400s（py-spy：get_pixmap_bytes → replay → draw_filled_paths，
#   即整图 path 逐条重放）。2400px + 只看右侧标题栏区后降到几十秒。
_FRAMENO_PX_CAP = 2400


def _frame_nos_disk_path(path):
    """图号识别结果的**旧**磁盘缓存路径（2026-10-20 已改落库，仅留作迁移提示）。

    主键改由 _frame_nos_db_key(path) 给出，内容存 drawing_frame_meta(pdf_name=键, kind='frame_nos')；
    本函数只返回历史路径，供人工比对/清理老文件，业务代码不再读写它。"""
    try:
        _key = _engine().parse_key_of(str(path))
        return os.path.join(_engine().cad_img_dir_for(_key), "frames", "_frame_nos.json")
    except Exception:                                        # noqa: BLE001
        return ""


def _frame_nos_db_key(path):
    """图号缓存的库内主键：图纸解析键（parse_key_of，去扩展名）。取不到返回 ""。"""
    try:
        return _engine().parse_key_of(str(path))
    except Exception:                                        # noqa: BLE001
        return ""


def _frame_meta_load(key, kind):
    """读 drawing_frame_meta 里的一份业务状态（缺表/无记录/异常 → None）。"""
    if not key:
        return None
    try:
        from backend.dal.biz_parse_persist import db_load_frame_meta as _impl
        return _impl(key, kind)
    except Exception:                                        # noqa: BLE001
        return None


def _frame_meta_save(key, kind, payload):
    """写 drawing_frame_meta（失败静默返回 False —— 丢状态只是下次重算）。"""
    if not key or not isinstance(payload, dict):
        return False
    try:
        from backend.dal.biz_parse_persist import db_save_frame_meta as _impl
        return bool(_impl(key, kind, payload))
    except Exception:                                        # noqa: BLE001
        return False


def _frame_no_disk_key(path, frames, _mp):
    """图号缓存键：源文件指纹 + 全量帧布局 + 已知产品图号集（② 的前缀过滤依赖它）。

    为什么必须带帧布局：_frame_drawing_nos 的输入就是 (path, frames, tb_meta)，
    帧布局一变（勾选/分区变化）结论就该重算，复用旧值会串号。
    """
    try:
        _mt = int(os.path.getmtime(path))
    except Exception:                                        # noqa: BLE001
        _mt = 0
    _fp = ",".join("%.1f:%.1f:%.1f:%.1f" % (
        float(f.get("x0", 0) or 0), float(f.get("y0", 0) or 0),
        float(f.get("x1", 0) or 0), float(f.get("y1", 0) or 0)) for f in frames)
    _mpk = ",".join(sorted({_engine()._safe_drawing_no(p.get("drawing_no"))
                            for p in (_mp or [])}))
    # ★ 2026-10-19：缓存版本盐。识别算法变动（本次新增图幅代号黑名单）必须 +1，
    #   否则旧 _frame_nos.json 里焊死的 "A1" 在重启后仍会命中、继续串号。
    return "%s|%d|%s|%s|v%d" % (os.path.abspath(str(path)), _mt, _fp, _mpk, _FRAMENO_VER)


def frame_nos_cached(path, frames, tb_meta=None):
    """读**已落库**的帧图号（与 frames 等长），缓存缺失/过期/长度不符 → []。

    ★ 2026-12-02（图号与图纸图片对不上）：解析收尾要把行图号对齐到帧图号，但
      `_frame_drawing_nos` 缺号时会触发逐帧 VLM（最坏 6×90s），不能在解析主链路里
      无条件跑。这里只读缓存：出图那一刻（`_cad_frame_images` 先算号再渲图）已经
      把结论落进 drawing_frame_meta，命中即同一份权威，解析/渲染不会各算一套。
    调用方拿到 [] 表示「还没有权威帧号」，保持原口径，不猜。
    """
    if not frames:
        return []
    try:
        _mp = (tb_meta or {}).get("multi_products") or []
        _k = _frame_nos_db_key(path)
        _d = _frame_meta_load(_k, "frame_nos") or {}
        if _d.get("key") != _frame_no_disk_key(path, frames, _mp):
            return []
        _nos = [str(x or "") for x in (_d.get("nos") or [])]
        return _nos if len(_nos) == len(frames) else []
    except Exception:                                        # noqa: BLE001
        return []


def _frame_drawing_nos(path, frames, tb_meta=None, log=None, doc=None):
    """★ 2026-10-14（用户要求）：图框 → 该框**自身**的图号。

    干什么用：① 出图文件名按图号命名（不再 frame_00/01，翻图全靠猜）；
              ② 前端「图纸大图」按图号快速过滤（输入 FBSA2A24001 只看这个产品的图）。

    三级取值，越靠前越权威：
      ① 逐框标题栏：tb_meta["multi_products"] 每个 product 带 frame bbox（与 detect_frames
         同源）+ drawing_no（CAD图层解析.extract_multi_products 从标题栏块 ATTRIB 抽出）——最准；
      ② 框内文字投票 + 标题栏区位加权：国标标题栏在框**右下角**，落在该区的图号 token 计 3 票、
         其余 1 票 → 总装图（明细栏里挂了一堆子件图号）不会被子件抢走图号；
         有已知产品图号前缀时，只认以它开头的 token（滤掉 GB5781 之类标准件代号噪声）；
      ③ （2026-11-13 已删除）产品级图号兜底 _frame_product_map：图号不再做频次投票。
    返回与 frames 等长的图号列表（拿不到为 ""）。"""
    out = [""] * len(frames)
    if not frames:
        return out
    _mp = (tb_meta or {}).get("multi_products") or []
    _ck = (str(path), len(frames), round(float(frames[0].get("x0", 0)), 1),
           round(float(frames[0].get("y0", 0)), 1),
           tuple(sorted({_engine()._safe_drawing_no(p.get("drawing_no")) for p in _mp}))[:4],
           _FRAMENO_VER)
    if _ck in _FRAME_NO_CACHE:
        return list(_FRAME_NO_CACHE[_ck])
    # ★ 2026-10-19（性能）：持久级缓存。② 的文字投票每次要把 14MB DXF 重读一遍
    #   （readfile ~13s）再 recursive_decompose 摊平（~5s），复解析纯浪费；
    #   ④ 有缺口时还会触一次 AI 兜底（渲染 + 问模型）。键含源文件指纹 + 帧布局
    #   + 产品图号集，任一变则重算，不存在串号风险。
    # ★ 2026-10-20（用户要求）：缓存实体从本地 _frame_nos.json 改为库表
    #   drawing_frame_meta(pdf_name=<图纸键>, kind='frame_nos')，载荷仍是 {"key":…, "nos":[…]}。
    _nos_key = _frame_nos_db_key(path)
    if _nos_key:
        _dj = _frame_meta_load(_nos_key, "frame_nos") or {}
        if _dj.get("key") == _frame_no_disk_key(path, frames, _mp):
            _cached = _dj.get("nos") or []
            if len(_cached) == len(frames):
                _FRAME_NO_CACHE[_ck] = tuple(_cached)
                return list(_cached)
    # ① 逐框标题栏（权威）
    try:
        for p in _mp:
            pf = p.get("frame") or {}
            d = _engine()._safe_drawing_no(p.get("drawing_no"))
            if not pf or not d:
                continue
            for i, fr in enumerate(frames):
                if out[i]:
                    continue
                if abs(float(pf.get("x0", 0)) - float(fr.get("x0", 0))) <= 2.0                         and abs(float(pf.get("y0", 0)) - float(fr.get("y0", 0))) <= 2.0                         and abs(float(pf.get("x1", 0)) - float(fr.get("x1", 0))) <= 2.0                         and abs(float(pf.get("y1", 0)) - float(fr.get("y1", 0))) <= 2.0:
                    out[i] = d
    except Exception:                                    # noqa: BLE001
        pass
    # ★ 2026-10-29（整张图纸块）：「整张图纸块」框没有标题栏，框里只有尺寸/饰面色号 ——
    #   文字投票会投出假图号（实测 WPDZ-2022-12.28整装图纸订单.dwg：6 框得到
    #   P2390/P1876/P2165/P1416/P2395/P1365，全是门板高度串），出图文件名跟着变垃圾。
    #   这类框直接拿**图纸标题**（主卧L型衣柜…）当显示名，不参与投票。
    for i, fr in enumerate(frames):
        if not out[i] and fr.get("sheet_block"):
            _t = str(fr.get("title") or "").strip()
            if _t:
                out[i] = _engine()._safe_drawing_no(_t)
    # ② 框内文字投票（标题栏在右下角 → 加权）
    _frame_sc = {}          # frame 下标 → {token: 票数}；③ 无 products 时靠它推顶层图号
    if not all(out):
        try:
            import ezdxf
            _w = path
            if doc is None:
                if str(path).lower().endswith(".dwg"):
                    _w = _engine()._cad_dwg_to_dxf(path)
                doc = ezdxf.readfile(_w)
            # ★ 2026-11-20：只摊平文字，不再 recursive_decompose 全图几何（33.6s → 0.05s）。
            _txt = [(x, y, t) for (x, y, t, _h) in _drawing_texts(doc)]
            # 已知产品图号前缀（大写）——有就只认这些前缀，滤掉标准件代号噪声
            _pref = [d.upper() for d in
                     {_engine()._safe_drawing_no(p.get("drawing_no")).split("-")[0] for p in _mp}
                     if d]
            for i, fr in enumerate(frames):
                if out[i]:
                    continue
                x0, y0 = float(fr.get("x0", 0)), float(fr.get("y0", 0))
                x1, y1 = float(fr.get("x1", 0)), float(fr.get("y1", 0))
                w, h = x1 - x0, y1 - y0
                if w <= 0 or h <= 0:
                    continue
                tb_x, tb_y = x1 - 0.45 * w, y0 + 0.30 * h     # 右下角标题栏区
                _sc = {}
                _sc_tb = {}                                    # 只在标题栏区出现的票
                # ★ 2026-10-19（图号修复）：「论套/件」数量词**就近**判定，替代旧整框
                #   _kit_ctx。大图框整框扫码会把明细栏里的 "set/套" 误当成令牌就近词，
                #   从而把标题栏的图幅代号 A1 放行成图号 → 5 个框全标 "A1"。改为只认距
                #   令牌本身 ≤ _KIT_NEAR（且 ≤ _KIT_NEAR_MAX）的「论套」词——唯 ZINUS
                #   风格左上角圆圈 "A1 1 set" 满足；图幅 A1 与明细栏相距甚远，不满足。
                _near_r = min(_KIT_NEAR * max(w, h), _KIT_NEAR_MAX)
                _set_pts = [(x, y) for (x, y, t) in _txt
                            if (x0 - 2 <= x <= x1 + 2 and y0 - 2 <= y <= y1 + 2)
                            and _KIT_CTX_RE.search(t)]
                for x, y, t in _txt:
                    if not (x0 - 2 <= x <= x1 + 2 and y0 - 2 <= y <= y1 + 2):
                        continue
                    _in_tb = (x >= tb_x and y <= tb_y)
                    for m in _NO_TOKEN_RE.findall(t):
                        # ★ 图纸幅面代号（A0–A4 / B0–B4，可带 +）绝不是图号，硬性排除
                        #   ——连 ZINUS 风格的就近「1 set」也不放行（当前工程图 A1 一律是
                        #   幅面；若某图真以 A1 为图号，④ AI 读图后同样会被本正则挡下，
                        #   落在 frame_XX 命名，绝不串成 "A1"）。位置无关，对所有 dwg 通用。
                        if _SHEET_FMT_RE.match(m):
                            continue
                        if len(m) < 5 or sum(c.isdigit() for c in m) < 3:
                            # 短令牌默认拒（图幅/材料规格）。仅当令牌附近真有「论套」
                            # 数量词（ZINUS 风格）才放行，且放行后仍需非图幅代号。
                            _near = any(abs(x - sx) <= _near_r and abs(y - sy) <= _near_r
                                        for (sx, sy) in _set_pts)
                            if not (_near and _KIT_NO_RE.match(m)):
                                continue
                        if _STD_CODE_RE.match(m):          # 标准件代号不是图号
                            continue
                        # ★ 2026-12-01：标题栏里的材料规格「x19x2 / x40x1 / x90x8」
                        #   与真图号同为 3 票，平票后整框被判无图号（BTT1174-16/24 实测）。
                        #   尺寸串是小写 x + 数字开头，图号不会长这样。
                        if m[:1] == "x" and len(m) > 1 and m[1].isdigit():
                            continue
                        if _pref and not m.upper().startswith(tuple(_pref)):
                            continue
                        _sc[m] = _sc.get(m, 0) + (3 if _in_tb else 1)
                        if _in_tb:
                            _sc_tb[m] = _sc_tb.get(m, 0) + 1
                if _sc:
                    _frame_sc[i] = _sc
                    # ★ 2026-12-01：标题栏里出现过的候选优先于正文交叉引用。
                    #   旧版把“同 BTT1122”这类备注也按总票数算，4 条备注压过标题栏
                    #   真图号 3 票 → 窄框整框判空。先信标题栏，没有才退回全框票。
                    _vote = _sc_tb or _sc
                    # ★ 必须独占鳌头才采信（2026-10-14 实测修正）：平票说明框里既有本图号
                    #   又有别的件号（五金/紧固件清单框就是这种），旧逻辑「平票取更长」会
                    #   挑中别的产品的最具体件号 → 跨产品串号。
                    _top = sorted(_vote.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))
                    _best, _bv = _top[0]
                    _second = _top[1][1] if len(_top) > 1 else 0
                    if _bv > _second:
                        out[i] = _engine()._safe_drawing_no(_best)
                    else:
                        # 平票且候选互不为前缀时，带「-」的通常是图号（BTT1174-09），
                        # 不带的是正文里引用的旧图号（BTT1122）。仅唯一命中才采信。
                        _hy = [k for k, v in _vote.items() if v == _bv and "-" in k]
                        if len(_hy) == 1:
                            out[i] = _engine()._safe_drawing_no(_hy[0])
                            continue
                        # 平票 → 取「根图号」：它是框内其他候选的前缀 ⇒ 本框是它的
                        #   总装图/明细图，用它命名至少产品归属是对的（跨产品串号更糟）。
                        for _a in sorted(_vote.keys(), key=lambda k: (len(k), k)):
                            if any(_b != _a and _b.upper().startswith(_a.upper())
                                   for _b in _vote.keys()):
                                out[i] = _engine()._safe_drawing_no(_a)
                                break
        except Exception as _e:                              # noqa: BLE001
            if log is not None:
                log.append(f"[cad] 图框-图号识别失败（不影响出图）："
                           f"{type(_e).__name__}: {str(_e)[:80]}")
    # ★ 2026-11-13（用户口径）：③ 产品级图号兜底（_frame_product_map 框内文字前缀投票）
    #   与 ② 候选的前缀投票分支已删除 —— 图号不再做频次投票，只走 ② 的确定性候选
    #   与 ④ AI 读图兜底。
    # ===== ④ AI 读图兜底（2026-10-14 用户明确：dwg 画法、图号位置多变，
    #       规则拿不到的一律让 AI 从图面读 —— 这才是灵活应对的解法）=====
    _miss = [i for i, v in enumerate(out) if not v]
    if _miss:
        _cfg = _engine().CONFIG.get("vlm", {}) or {}
        if _cfg.get("base_url") and _cfg.get("model"):
            try:
                _vlm_chat = _engine()._get_vlm_chat()
                _tmpdir = os.path.join(_engine().cad_img_dir_for(str(_ck[0] or "")), "_frameno_tmp")
                _AskNo = (VISION_FIRST_RULE + "\n这张工程图纸的图号/件号是什么？常见位置：左上角圆圈编号"
                          "（旁边可能写 1 set）、标题栏的 DWG NO / DRAWING NO / "
                          "MODULE NAME / 型号。注意：A0/A1/A2/A3/A4 是纸张幅面不是图号，"
                          "不要返回；只返回真正的图号格内容。找不到就返回空串。"
                          "只返回 JSON：{\"drawing_no\":\"...\"}")
                _n_ai = 0
                # 传输版图（frame_XX.ai1600.jpg）按图纸落在 <结果目录>/frames/；
                # 缓存改落库后不再有 _nos_p 变量，目录直接由图纸键推导（推导失败留空 → 走现场渲染）。
                try:
                    _fdir = (os.path.join(_engine().cad_img_dir_for(_nos_key), "frames")
                             if _nos_key else "")
                except Exception:                                # noqa: BLE001
                    _fdir = ""
                # ★ 2026-11-13（性能）：缺图号的帧**一次性批量出图**。
                #   旧码是逐帧各调一次 _cad_render_frames_vector(limit=1) —— 每调一次
                #   都要重读 41MB DXF 再画一遍，YD108B 实测 6 帧白等几分钟。
                #   recs 里带 index（= frames 全局下标），按它回填，顺序不会串。
                _pre_imgs = {}
                try:
                    _batch = []
                    for i in _miss[:6]:
                        _has_tr = False
                        try:
                            _has_tr = bool(_fdir) and os.path.isfile(
                                os.path.join(_fdir, "frame_%02d.ai1600.jpg" % i))
                        except Exception:                    # noqa: BLE001
                            _has_tr = False
                        if not _has_tr:
                            _batch.append(i)
                    if _batch:
                        os.makedirs(_tmpdir, exist_ok=True)
                        # ★ 2026-11-13（性能）：渲染范围收窄到「右侧 45% + 全高」。
                        #   图号/标题栏在这条竖带里；整图渲染在 YD108B（5.5 万实体、单框=整图）
                        #   上要 400s，收窄后 path 数同步下降。读不到时仍走既有
                        #   「未编号-<图框标题>」兜底，来源不丢。
                        _bt = []
                        for _i in _batch:
                            _fr = dict(frames[_i] or {})
                            try:
                                _fx0 = float(_fr.get("x0")); _fy0 = float(_fr.get("y0"))
                                _fx1 = float(_fr.get("x1")); _fy1 = float(_fr.get("y1"))
                                _fw = _fx1 - _fx0; _fh = _fy1 - _fy0
                                if _fw > 0 and _fh > 0:
                                    _fr["x0"] = _fx0 + _fw * 0.55
                                    _fr["w"] = _fw * 0.45
                            except Exception:                    # noqa: BLE001
                                pass
                            _bt.append(_fr)
                        _recs = _engine()._cad_render_frames_vector(
                            str(path), _bt, _tmpdir, [],
                            limit=len(_bt), px_cap=_FRAMENO_PX_CAP, keep_dark=True,
                            text_only=True) or []
                        for _k, _rec in enumerate(_recs):
                            try:
                                _gi = int(_rec.get("index"))
                            except Exception:                # noqa: BLE001
                                _gi = _batch[_k] if _k < len(_batch) else None
                            _f = str((_rec.get("file") or ""))
                            if _gi is not None and _f:
                                _pre_imgs[_gi] = _f
                except Exception as _e:                      # noqa: BLE001
                    _pre_imgs = {}
                    if log is not None:
                        log.append("[cad] 缺图号帧批量出图失败（改用逐帧）："
                                   f"{type(_e).__name__}: {str(_e)[:60]}")
                for i in _miss[:6]:                              # 最多问 6 帧，控住成本
                    _img = ""
                    # ★ 2026-10-19（性能）：优先用**已存在的传输版**（1600px）——
                    #   语义层喂图用的就是它，VLM 读图号同档可读；零渲染、零 DXF
                    #   重读（旧套路现场渲一张 = readfile 27s + 渲染 56s，只为问
                    #   模型一句「图号是什么」）。缺图号的框文件名恒为 frame_%02d
                    #   （_frame_file_names 口径：无图号 → frame_XX.png）。
                    try:
                        if _fdir:
                            _t = os.path.join(_fdir, "frame_%02d.ai1600.jpg" % i)
                            if os.path.isfile(_t):
                                _img = _t
                    except Exception:                            # noqa: BLE001
                        _img = ""
                    if not _img:
                        # 没有传输版 → 用上面那次批量渲染的成品（见 _pre_imgs）。
                        _img = str(_pre_imgs.get(i, "") or "")
                    if not _img or not os.path.isfile(_img):
                        continue
                    try:
                        _r = _vlm_chat(_cfg, [
                            {"role": "system",
                             "content": "你是工程图纸识读器，只输出 JSON，不要解释。"},
                            {"role": "user", "content": [
                                {"type": "text", "text": _AskNo},
                                {"type": "image_url",
                                 "image_url": {"url": _engine()._image_to_dataurl(_img)}}]}],
                            timeout=90, max_tokens=200, retries=1)
                        _txt = str(_r or "")
                        _m = re.search(r'\{\s*"drawing_no"\s*:\s*"([^"]*)"\s*\}', _txt)
                        if not _m:                               # 退化：整个回答第一行
                            _m = re.search(r"\b([A-Za-z][A-Za-z0-9-]{1,24})\b", _txt)
                        _no = _engine()._safe_drawing_no(_m.group(1) if _m else "")
                        if _no and not _STD_CODE_RE.match(_no):
                            out[i] = _no
                            _n_ai += 1
                    except Exception:                            # noqa: BLE001
                        continue
                if _n_ai and log is not None:
                    log.append(f"[cad] 图框-图号：AI 读图兜底补回 {_n_ai} 帧"
                               f"（规则识别不到时，由模型看图回答图号）")
            except Exception as _e2:                             # noqa: BLE001
                if log is not None:
                    log.append("[cad] 图框-图号 AI 兜底失败（不影响出图）："
                               "%s: %s" % (type(_e2).__name__, str(_e2)[:60]))
    # ===== ⑤ 最终兜底（用户口径 2026-11-09）：图号是「来源记录」用的。
    #   四级规则都拿不到真实图号时，不能让部件挂空图号（来源丢失）——
    #   用图框标题（产品名，如「主卧L型衣柜」）当图号，目的仍是记录来源。
    #   加前缀「未编号-」标明这不是真图号，是按产品名生成的来源标识。
    for i, v in enumerate(out):
        if v:
            continue
        _t = str((frames[i] or {}).get("title") or "").strip()
        if _t:
            out[i] = _engine()._safe_drawing_no("未编号-" + _t)
    _FRAME_NO_CACHE[_ck] = tuple(out)
    # ★ 2026-10-20（用户要求）：图号结果落库（drawing_frame_meta，kind='frame_nos'）。
    #   ④ 有缺口且 AI 没补回 → **不落库**：下次模型恢复了还能重试，
    #   不会把「缺图号的半成品」焊死成缓存（实测 ④ 曾因全黑删图静默失败）。
    if _nos_key and not (_miss and not _n_ai):
        _frame_meta_save(_nos_key, "frame_nos",
                         {"key": _frame_no_disk_key(path, frames, _mp), "nos": out})
    return out


# ★ 2026-10-22（用户反馈「订单号没抓取到」·实测 无锡26040277建发青江悦府2-2-102混油柜单.dwg）：
#   图森标题栏把「订单号：」与值「无锡26040277」**上下竖排**——实测标签
#   (620616.9, 374494.5)、值 dy=-252.6 dx=0；且该图 MTEXT 全部取不到字高（h=0 →
#   band 恒等于 20），原逻辑只认「标签右侧同水平带」→ 右带恒空、订单号恒丢失。
#   竖排候选按 |dy| 取最近，与右带候选一起进投票。横竖带宽单位=绘图单位
#   （该图 INSUNITS=4 即 mm；实测 252.6 处是值、759 处是公司名 TUCSON、
#   1312 处是下一行标签「工程名称：」——最近者即值，其余无数字候选被数字校验滤掉）。
_ORDER_VBAND_DY = 1500.0


def _order_no_candidates(x, y, h, label_text, items):
    """一个订单号标签的候选值序列（优先级：① 右侧同水平带 ② 下方同竖带 ③ 上方同竖带）。

    ① 原逻辑：0 < dx ≤ 3000 且 |dy| ≤ max(字高×1.5, 20)，按 dx 升序；
    ②/③ 竖排兜底：|dx| ≤ max(band×2, 120)、|dy| ≤ 1500，按 |dy| 升序。
    调用方按序取第一个「含数字且长度≥3」的值投票，每个标签只投一票。"""
    _band = max(h * 1.5, 20.0)
    _vb = max(_band * 2, 120.0)
    out = []
    _right = sorted((x2 - x, t2) for (x2, y2, _h2, t2) in items
                    if t2 != label_text and 0 < (x2 - x) <= 3000 and abs(y2 - y) <= _band)
    out.extend(t for _d, t in _right)
    _below = sorted((-(y2 - y), t2) for (x2, y2, _h2, t2) in items
                    if t2 != label_text and abs(x2 - x) <= _vb
                    and -_ORDER_VBAND_DY < (y2 - y) < 0)
    out.extend(t for _d, t in _below)
    _above = sorted(((y2 - y), t2) for (x2, y2, _h2, t2) in items
                    if t2 != label_text and abs(x2 - x) <= _vb
                    and 0 < (y2 - y) <= _ORDER_VBAND_DY)
    out.extend(t for _d, t in _above)
    return out


def _extract_order_no(path, log=None):
    """★ 2026-10-14（用户要求）：从图纸里提取**一个订单号**，拿不到返回 ""。

    步骤：① 摊平全图文字拿坐标；② 找标签文字（订单号/合同号/…）；
          ③ 取标签**右侧**、同一水平带（|dy| ≤ 字高×1.5，且 ≤3000 单位）内最近的文字当值；
          ④ 值必须含数字（滤掉「以合同为准」这类中文说明）；⑤ 多处命中按出现次数投票取其一。
    ⚠️ 只提取一次：结果按 (路径, mtime) 缓存；主链路 cad 落库前单点调用一次，不进逐帧循环。

    ★ 2026-10-22（用户反馈「订单号没抓取到」）：步骤③ 增补**竖排兜底**——图森标题栏
       标签与值上下排列（右带恒空），按「右带 → 下方竖带 → 上方竖带」优先级取第一个
       含数字的值（见 _order_no_candidates 实测参数）。"""
    if not path or not os.path.isfile(path):
        return ""
    try:
        _ck = (str(path), round(os.path.getmtime(path), 1))
    except Exception:                                    # noqa: BLE001
        _ck = (str(path), 0)
    if _ck in _ORDER_NO_CACHE:
        return _ORDER_NO_CACHE[_ck]
    no = ""
    try:
        import ezdxf
        _w = path
        if str(path).lower().endswith(".dwg"):
            _w = _engine()._cad_dwg_to_dxf(path)
        doc = ezdxf.readfile(_w)
        # ★ 2026-11-20：与 _frame_drawing_nos 共用「只摊平文字」实现，
        #   避免同一张图为了取一个订单号再 recursive_decompose 一次全图几何。
        _items = []
        # ★ 2026-11-27 修复：_drawing_texts 返回 (x, y, text, h)，
        #   旧写法按 (x, y, h, text) 解包 → 文字被当成字高、高度被当成原文，
        #   _clean_order_text 收到的是 "0.0" → 全文永远找不到「订单号」标签，
        #   图纸标题栏写了 HTQC… 也会落空（五金图纸实测 order_no=""）。
        for x, y, _raw, h in _drawing_texts(doc):
            _t = _engine()._clean_order_text(_raw)
            if _t:
                _items.append((x, y, h, _t))
        _vote = {}
        for x, y, h, t in _items:
            if not _ORDER_LABEL_RE.match(t.strip()):
                continue
            # 候选按「右带 → 下方竖带 → 上方竖带」优先级排序，取第一个像单号的值；
            # 每个标签只投一票（不拆票，避免同标签的多候选互相稀释）。
            for _c in _order_no_candidates(x, y, h, t, _items):
                _v = _c.strip().split()[0] if _c.strip() else ""
                if len(_v) >= 3 and any(c.isdigit() for c in _v):
                    _vote[_v] = _vote.get(_v, 0) + 1
                    break
        if _vote:
            no = max(_vote.items(), key=lambda kv: (kv[1], len(kv[0])))[0][:64]
    except Exception as _e:                              # noqa: BLE001
        if log is not None:
            log.append(f"[cad] 订单号提取失败（不影响解析）：{type(_e).__name__}: {str(_e)[:60]}")
    _ORDER_NO_CACHE[_ck] = no
    return no


def pdf_img_dir_for(stem):
    """解析结果目录下的 pdf_img 子层（图片在下一层，与用户现有布局一致）。"""
    return _engine().norm_path(os.path.join(_engine().resolve_result_dir(stem), "pdf_img"))
