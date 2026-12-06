# -*- coding: utf-8 -*-
"""图框 / 区域检测与读图入口（标题栏定框、zone 过滤、帧归属、轮廓与厚度）

★ 2026-10-20 单体拆分（阶段三）：本模块自 backend/cad_parser.py 按职责拆出，
  正文原样搬迁（含注释），行为零变更；cad_parser.py 现为门面，按名 re-export。
"""

import copy
import os
import re
import threading
from collections import OrderedDict

from common import cancel_ctx as _cx      # 2026-10-21：图框/分区检测的大循环可中断

from backend.cad_dxf import (
    _dxf_codepage,
    _ezdxf_raw,
    _libredwg_to_dxf,
    _oda_to_dxf,
    _pg,
    resolve_dxf,
)

from backend.cad_text import (
    _ATTR_CORE_FIELDS,
    _build_attr_row,
    _is_mingxi_row,
    _is_titleblock,
    _map_attribs,
    _titleblock_meta_from,
)


def _read_cad_zones(path, ext, keep_dxf, return_doc, zone_indices):
    """分区剔除版 read_cad（2026-10-16）：**在解析层就过滤，少解析数据**。

    流程（doc 全程只 readfile 一次，绝不读两遍）：
      1. 按扩展名分派：.dxf 直接用；.dwg 先 LibreDWG（失败退 ODA / ezdxf 原生）转 DXF；
      2. ezdxf.readfile 读入 doc（唯一一次全量解析，省不掉 —— 分区在哪就藏在图元里）；
      3. 在同一份 doc 上 detect_frames + detect_zones 算出大分区（两次都是轻量扫描，
         只碰 4 点闭合多段线和大字号文字，不建 raw dict）；
      4. 按前台勾选的下标取分区 → 带 zones 调 _ezdxf_raw，分区外实体**抽取前即跳过**。

    为什么必须在这一步做完（而不是 read_cad 返回后再 filter_raw_by_zones）：
      · 旧路径先把全部图元抽成 dict（面积/周长/标注解析/MTEXT 清洗/属性读取全跑完）才扔，
        分区大的图（如 A项目图纸 24.7MB）白烧一大截 CPU 和内存；
      · ②预处理（轮廓成环/标注绑定/视图聚类）、②b 属性块直读、标题栏元数据全部从 raw
        这些列表出发 —— 在源头就只剩选中分区，下游天然干净，不存在「切完框再裁已污染」。

    铁律（与旧版一致）：识别不到分区 / 勾选下标越界 → 直接抛 RuntimeError 中止，
    绝不静默退化成「解析整份图」——用户拿到没过滤的假全量比报错更糟。
    """
    dxf_path, reader, tmp = path, "ezdxf", None
    if ext == ".dwg":
        conv = _libredwg_to_dxf(path)          # 优先 LibreDWG
        if conv:
            dxf_path, reader, tmp = conv, "libredwg", conv
        else:
            conv = _oda_to_dxf(path)           # 兜底 ODA
            if conv:
                dxf_path, reader, tmp = conv, "oda", conv
            else:
                dxf_path, reader, tmp = path, "ezdxf-native", None
    elif ext != ".dxf":
        raise ValueError("仅支持 DWG/DXF（PDF 请走 几何量算.py）：%s" % ext)

    from backend.cad_entity_evidence import read_document
    _enc = _dxf_codepage(dxf_path)
    try:
        doc = read_document(dxf_path, encoding=_enc)
    except Exception:
        try:
            doc = read_document(dxf_path)
        except Exception as e:
            raise RuntimeError("无法读取 DWG/DXF（%s）：%s" % (reader, e))
    _pg(10, "① 解析层 · ezdxf 读入 DXF 成功（分区剔除模式）")

    # 分区识别：两次轻量扫描都复用同一份 doc（不重复 readfile）
    frames = detect_frames(dxf_path, doc=doc)
    zones = detect_zones(dxf_path, doc=doc, frames=frames)
    _zi_set = {int(x) for x in zone_indices}
    _sel = [z for i, z in enumerate(zones) if i in _zi_set]
    if not _sel:
        raise RuntimeError(
            "勾选的大分区 %s 不在本图分区列表（共 %d 个：%s）→ 按铁律中止解析，"
            "绝不静默退化成全量解析"
            % (sorted(_zi_set), len(zones),
               "/".join(str(z.get("name") or i) for i, z in enumerate(zones)) or "无"))
    _pg(12, "① 解析层 · 分区已识别（全图 %d 个，选中 %d 个）→ 按分区剔除实体后抽取"
          % (len(zones), len(_sel)))
    raw = _ezdxf_raw(dxf_path, reader, tmp=tmp, keep_tmp=keep_dxf,
                      return_doc=return_doc, zones=_sel, doc=doc, original_source=path)
    # 把分区判定结果随 raw 带出去：②d 要用「选中分区内的图框下标」裁框，
    # 日志要用剔除计数（口径与旧版 filter_raw_by_zones 完全一致）。
    # _zone_frames_all：②d 直接复用这份图框，不用拿同一份 doc 再跑一次 detect_frames。
    raw["_zones"] = _sel
    raw["_zone_keep_frames"] = {i for z in _sel for i in (z.get("frame_indices") or [])}
    raw["_zone_frames_all"] = frames
    return raw


def read_cad(path, keep_dxf=False, return_doc=False, zone_indices=None, no_copy=False):
    """① 底层文件解析层入口：分派 DWG/DXF，返回结构化原始图元。

    keep_dxf=True —— 保留 DWG 转出的中间 DXF（返回 raw["source"] 指向它且文件仍在）。
      ②d 多产品图框检测需要二次遍历这份 DXF；默认 False 保持旧行为（读完即删）。
    return_doc=True —— 额外把已解析的 ezdxf doc 挂到 raw["_doc"]（见 _ezdxf_raw 注释）。
      调用方用完应自行 pop 掉，避免 doc 随 raw 一起被长期持有。
    zone_indices=None —— 旧行为：解析整份图纸的实体。
                       给了（前台勾选的大分区下标）—— 走 _read_cad_zones：
                       **分区剔除下沉到解析层**，分区外图元在抽取前就被跳过
                       （详见该函数注释：少解析数据 + 下游天然干净 + 铁律不静默全量）。

    ★ 2026-12-01（A12 实测）：`no_copy=True` 跳过 read_cad 进程缓存，直接返回
      本次新建的 raw。图纸检查阶段只调用一次 analyze，随后结果由 cad_precheck
      持有；旧版首次也强制 deepcopy 一份上百 MB 的 raw，单次就卡 5 分钟。
      仅检查入口使用；普通解析仍走缓存 + 深拷贝，保证互不污染。
    """
    if no_copy:
        return _read_cad_uncached(path, keep_dxf=keep_dxf,
                                  return_doc=return_doc, zone_indices=zone_indices)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)

    _key = _read_cad_memo_key(path, keep_dxf, return_doc, zone_indices)
    if _key is None:
        # 极少数取不到 stat 的场景（如特殊文件系统）：退回不缓存，保持旧行为。
        return _read_cad_uncached(path, keep_dxf=keep_dxf,
                                  return_doc=return_doc, zone_indices=zone_indices)

    # 同一 key 串行：两个并发请求不会各跑一遍 28s 的解析；不同 key 仍可并行。
    with _read_cad_key_lock(_key):
        _hit = _read_cad_memo_get(_key)
        if _hit is not None:
            _cached_raw, _doc = _hit
            print("[cad·计时] read_cad 命中缓存（%s，%d 实体）"
                  % (os.path.basename(str(path)), int(_cached_raw.get("entity_total") or 0)))
            return _read_cad_materialize(_cached_raw, _doc, return_doc)

        _raw = _read_cad_uncached(path, keep_dxf=keep_dxf,
                                  return_doc=return_doc, zone_indices=zone_indices)
        # 缓存里去掉 _doc（doc 单独存、只给 return_doc=True 的调用方）；
        # 返回给本次调用方的是深拷贝，缓存本身不被下游修改。
        _cached_raw = {k: v for k, v in _raw.items() if k != "_doc"}
        _doc = _raw.get("_doc")
        _read_cad_memo_put(_key, _cached_raw, _doc)
        return _read_cad_materialize(_cached_raw, _doc, return_doc)


def _read_cad_uncached(path, keep_dxf=False, return_doc=False, zone_indices=None):
    """read_cad 的实际解析体；缓存层只包这一层，不改原有 DWG/DXF 分派。"""
    ext = os.path.splitext(path)[1].lower()
    if zone_indices:
        return _read_cad_zones(path, ext, keep_dxf=keep_dxf,
                               return_doc=return_doc, zone_indices=zone_indices)
    if ext == ".dxf":
        return _ezdxf_raw(path, "ezdxf", return_doc=return_doc)
    if ext == ".dwg":
        conv = _libredwg_to_dxf(path)          # 优先 LibreDWG
        if conv:
            return _ezdxf_raw(conv, "libredwg", tmp=conv, keep_tmp=keep_dxf,
                              return_doc=return_doc, original_source=path)
        conv = _oda_to_dxf(path)               # 兜底 ODA
        if conv:
            return _ezdxf_raw(conv, "oda", tmp=conv, keep_tmp=keep_dxf,
                              return_doc=return_doc, original_source=path)
        return _ezdxf_raw(path, "ezdxf-native", return_doc=return_doc)  # 兜底 ezdxf 原生读
    raise ValueError("仅支持 DWG/DXF（PDF 请走 几何量算.py）：%s" % ext)


# ---- read_cad 进程内缓存（同图纸 + 同参数只解析一次）-------------------------
_READ_CAD_MEMO = OrderedDict()          # key -> (raw_without_doc, doc_or_None)
_READ_CAD_MEMO_MAX = 2
_READ_CAD_MEMO_LOCK = threading.Lock()
_READ_CAD_KEY_LOCKS = {}


def _read_cad_memo_key(path, keep_dxf, return_doc, zone_indices):
    """源文件指纹 + 全部影响 raw 的入参；取不到 stat 返回 None（不缓存）。"""
    try:
        _st = os.stat(path)
        from backend import cad_void_frames as _CVF
        _void_on = bool(_CVF.enabled())
    except Exception:                                        # noqa: BLE001
        return None
    _zi = tuple(sorted({int(x) for x in zone_indices})) if zone_indices else None
    return (os.path.abspath(str(path)), int(_st.st_mtime_ns), int(_st.st_size),
            bool(keep_dxf), bool(return_doc), _zi, _void_on,
            str(os.environ.get("CAD_BLOCK_LAYERS") or "").strip())


def _read_cad_key_lock(key):
    with _READ_CAD_MEMO_LOCK:
        _lock = _READ_CAD_KEY_LOCKS.get(key)
        if _lock is None:
            _lock = threading.Lock()
            _READ_CAD_KEY_LOCKS[key] = _lock
        return _lock


def _read_cad_memo_get(key):
    with _READ_CAD_MEMO_LOCK:
        _hit = _READ_CAD_MEMO.get(key)
        if _hit is not None:
            _READ_CAD_MEMO.move_to_end(key)
        return _hit


def _read_cad_memo_put(key, raw, doc):
    if _READ_CAD_MEMO_MAX <= 0:
        return
    with _READ_CAD_MEMO_LOCK:
        _READ_CAD_MEMO[key] = (raw, doc)
        _READ_CAD_MEMO.move_to_end(key)
        while len(_READ_CAD_MEMO) > _READ_CAD_MEMO_MAX:
            _old_key, _ = _READ_CAD_MEMO.popitem(last=False)


def _read_cad_materialize(raw, doc, return_doc):
    """命中/落缓存后给调用方的独立副本：避免第二次调用读到上一次的脏标记。"""
    _out = copy.deepcopy(raw)
    if return_doc and doc is not None:
        _out["_doc"] = doc
    return _out


def clear_read_cad_cache():
    """测试/部署切换用：清空 read_cad 进程内缓存。"""
    with _READ_CAD_MEMO_LOCK:
        _READ_CAD_MEMO.clear()
        _READ_CAD_KEY_LOCKS.clear()



# ==========================================================================
# 统一入口：① → ② → ③
# ==========================================================================
# ==========================================================================
# ②d 多产品解析：图框检测 → 按框分组 → 产品树装配  —— 2026-10-10 新增
# ==========================================================================
# 为什么必须有这一层：
#   一套 DWG 里往往摊着**几十张图框**（总装图 + 各级部件图 + 下料图/展开图），
#   每张图框有自己的标题栏（图号/名称/材料）和明细表（子件清单）。
#   旧版 extract_block_attributes 把**全图所有 INSERT 混在一起**聚合，于是：
#     · titleblock_meta 是单个 dict，多张标题栏互相 update 覆盖 → 只剩最后一张的身份；
#     · 明细表行平铺成一坨，分不清哪行属于哪个产品 → 装配关系全丢。
#   本层把「一张图框 = 一张图纸 = 一个产品/部件」作为硬约束，先切框再解析，
#   最后用图号前缀把各图框装成产品树（FBSA2A24001-3-2 ⊂ FBSA2A24001-3 ⊂ FBSA2A24001）。
#
# ⚠ 图框块名匹配必须精确（与 _is_titleblock 同理）：
#   本 CAD 系统的块名统一带 "ZwmFrameMain_25_..." 前缀，一旦用泛 "frame" 匹配，
#   会把明细表行块也当成图框 → 分组全乱。只认：中文「图框」、A4^_^分区图框、FrameMain_N_A4。
_FRAME_NAME_RE = re.compile(r"(A\d\^_\^分区图框|坚朗图框|ZN图框|图框|源氏图框)", re.I)


# ★ 2026-10-12 修正（用户实测：「生产图纸区有 31 张，界面只检出 27 张」）：
#   旧阈值 _FRAME_MIN_W/H = 300×200 把**缩小排版的 A4 小图框**整批漏掉——
#   A项目图纸 生产图纸区有 5 个 74×52 ~ 223×158 的 A4 比例小框（同一套
#   ZwmFrameMain 分区图框块，只是 INSERT scale 小），旧规则全进 rejected，
#   27 + 5 = 32 张只认出 27 张。单纯压低尺寸阈值又不行：会签栏 442×30 会混进来。
#   改成「绝对尺寸下限 + 长宽比窗口」双条件：
#     下限 40×25 挡灰尘块/点状块；长宽比 0.4~2.5 挡会签栏（442×30、10×147，
#     长宽比 ≈14.5）和条状表格块（工程类1_B strips 长宽比 3.9~18，块名也不含「图框」）。
#   实测新规则：45 框全收（方案图纸 13 + 生产图纸 32），只拒 2 个会签栏。
_FRAME_MIN_W = 40.0
_FRAME_MIN_H = 25.0

# ★ 2026-11-17（「分析一次并缓存」）：detect_frames 自读路径的进程内记忆。
#   键 = (源文件绝对路径, mtime_ns, size, min_w, min_h, 作废框开关)。
#   只放最近几个图纸，命中返回逐框拷贝（调用方会写 void/title/role）。
_DETECT_MEMO: dict = {}
_DETECT_MEMO_MAX = 4


# A4 横 = 297/210 ≈ 1.414，A4 竖 ≈ 0.707；窗口放宽到 0.4~2.5 兼容 A3/A2 与非标竖板
_FRAME_ASPECT_LO = 0.4
_FRAME_ASPECT_HI = 2.5


# —— 无图框块的「标题栏矩形」逐框切分（2026-10-19，用户需求：未勾指定图框也要 1 图号 1 图）——
# 背景：detect_frames 只认「图框块」（INSERT 块名命中 _FRAME_NAME_RE）。外单/拼版图
# 常没有这种块 —— 图框是画出来的线条、标题栏是普通 TEXT。旧路径此时退「视图聚类」：
# 一帧跨多张图纸 → 一个图号一张图落空（实测 001 (1).dwg：2 条拼版带 × 各 9 张图纸，
# 聚类出 8 个视图帧、5 帧被错标幅面代号 A1，真正的 5 个图号全看不到）。
# 思路（零额外 I/O，直接用 preprocess 已产出的 contours/texts）：
#   ① 候选 = 闭合近矩轮廓（fill≥0.70）且框内含 ≥2 个标题栏标记词；
#   ② 剔「拼版带框」：候选框住 ≥3 个其它候选中心且宽 ≥0.8×全图文字跨度 → 整行外框，非图纸；
#   ③ 嵌套去重：中心落在更大已保留框内的是标题栏格子/表格单元 → 丢；
#   ④ 剔小格子：面积 < 最大框 1/20 且框内无任何图号样 token（会签栏/修订格不配当一张图纸）。
_TB_MARKERS = ("图号", "图名", "DWGNO", "DRAWINGNO", "DRAWINGNUMBER", "比例", "SCALE",
               "设计", "审核", "批准", "制图", "日期", "DATE", "TITLE", "VERSION",
               "材料", "MATERIAL", "数量", "QTY", "PROJECT", "客户")


# 图号样 token：字母开头、可含 - 分段；长≥5 且数字≥3 才算，排除标准件代号/幅面代号。
# 与 business_logic.biz_bom_pipeline._frame_drawing_nos 的投票口径保持一致。
_TB_TOKEN_PAT = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*")
_TB_STD_PAT = re.compile(r"^(?:DIN|GB|ISO|ANSI|JIS|BS|EN|ASTM|NF|UNI|ASME|QC|JB)\d", re.I)
_TB_SHEET_PAT = re.compile(r"^[AB][0-4]\+?$", re.I)

# 2026-11-06（用户铁律「框内有栏位即图框」）：判定「这个闭合框是不是一张图纸」的放宽口径。
#   旧规则：框内必须有 ≥2 个标题栏标记词（图号/图名/DWGNO…）→ 手绘框/英标题栏/纯明细表框
#   因为不带这些精确词而被整批漏掉（Module Sofa-Seat module.dwg：13 个含 30~82 栏位的框只认出 6 个）。
#   新规则（_is_field_frame）：满足其一即认作图框 ——
#     · 有 ≥2 标记词 且（含图号样 token 或 框内文字 ≥ _TB_MIN_FIELDS）；或
#     · 框内文字极密集（≥ _TB_RICH_FIELDS，即便没有标题栏关键词也认，避免漏掉纯明细表框）。
#   无图号 + 文字又少（会签栏/修订格/图框格线碎片）仍判为非图框。
_TB_MIN_FIELDS = 8
_TB_RICH_FIELDS = 15


def _tb_text_index(texts):
    """文字空间索引（shapely STRtree）：{keep, tree}；建不起来返回 None。

    ★ 2026-11-13：图框判定原来每个矩形都全表扫 26067 条文字（_is_field_frame 一次
      要扫 2~3 遍，141 个候选 → 数百万次 Python 比较），是 8.7MB 图纸「图框检测」
      单步多花 100s 的直接原因。索引只是**查询加速器**，不参与任何判定。
    """
    try:
        from shapely.geometry import Point
        from shapely import STRtree
        keep, pts = [], []
        for t in texts or []:
            p = t.get("pos") or [None, None]
            if p[0] is None:
                continue
            keep.append(t)
            pts.append(Point(float(p[0]), float(p[1])))
        if not pts:
            return None
        return {"keep": keep, "tree": STRtree(pts)}
    except Exception:                                         # noqa: BLE001
        return None


def _tb_rect_texts(rect, texts, index=None):
    """落在矩形内（含 2 单位容差）的文字列表。"""
    x0, y0, x1, y1 = rect
    if index:
        try:
            from shapely.geometry import box as _box
            idx = index["tree"].query(_box(x0 - 2, y0 - 2, x1 + 2, y1 + 2))
            keep = index["keep"]
            return [keep[int(i)] for i in idx]
        except Exception:                                     # noqa: BLE001
            pass                                              # 索引异常 → 退回全表
    out = []
    for t in texts:
        p = t.get("pos") or [None, None]
        if p[0] is None:
            continue
        if x0 - 2 <= p[0] <= x1 + 2 and y0 - 2 <= p[1] <= y1 + 2:
            out.append(t)
    return out


def _tb_marker_count(rect, texts, index=None):
    """框内标题栏标记词**种数**（去空格/标点后匹配，容忍「DWG NO. / 图 号」写法）。"""
    mk = set()
    for t in _tb_rect_texts(rect, texts, index):
        s = re.sub(r"[^A-Z0-9\u4e00-\u9fff]", "",
                   str(t.get("text") or t.get("content") or "").upper())
        if not s:
            continue
        for m in _TB_MARKERS:
            if m in s:
                mk.add(m)
                break
    return len(mk)


def _tb_has_drawing_no(rect, texts, index=None):
    """框内是否有图号样 token（长≥5、数字≥3、非标准件/幅面代号）。"""
    for t in _tb_rect_texts(rect, texts, index):
        for m in _TB_TOKEN_PAT.findall(str(t.get("text") or t.get("content") or "")):
            if len(m) >= 5 and sum(ch.isdigit() for ch in m) >= 3 \
                    and not _TB_STD_PAT.match(m) and not _TB_SHEET_PAT.match(m):
                return True
    return False


def _is_field_frame(rect, texts, min_fields=_TB_MIN_FIELDS, rich_fields=_TB_RICH_FIELDS,
                    index=None):
    """判定「这个闭合框是不是一张图纸」—— 2026-11-06 用户铁律「框内有栏位即图框」。

    · 有 ≥2 标题栏标记词 且（含图号样 token 或 框内文字 ≥ min_fields）→ 是；
    · 框内文字极密集（≥ rich_fields，纯明细表/栏位框也算）→ 是；
    其余（无标记词 + 文字稀少、会签栏/修订格/图框格线碎片）→ 否。
    """
    n_mk = _tb_marker_count(rect, texts, index)
    n_tx = len(_tb_rect_texts(rect, texts, index))
    if n_mk >= 2 and (n_tx >= min_fields or _tb_has_drawing_no(rect, texts, index)):
        return True
    if n_tx >= rich_fields:
        return True
    return False


def _drawing_no_from_texts(texts, frame):
    """框内文字投票取本框图号（标题栏无属性块时的产品身份兜底，2026-10-19）。

    口径与 biz_bom_pipeline._frame_drawing_nos ② 一致：图号样 token；标题栏区
    （右下 45%×30%）票权 ×3；最高票胜出，平票取更长者。拿不到返回 ""。"""
    if not frame:
        return ""
    x0, y0 = float(frame.get("x0", 0)), float(frame.get("y0", 0))
    x1, y1 = float(frame.get("x1", 0)), float(frame.get("y1", 0))
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return ""
    tb_x, tb_y = x1 - 0.45 * w, y0 + 0.30 * h
    sc = {}
    for t in texts:
        p = t.get("pos") or [None, None]
        if p[0] is None:
            continue
        if not (x0 - 2 <= p[0] <= x1 + 2 and y0 - 2 <= p[1] <= y1 + 2):
            continue
        in_tb = (p[0] >= tb_x and p[1] <= tb_y)
        for m in _TB_TOKEN_PAT.findall(str(t.get("text") or t.get("content") or "")):
            if len(m) < 5 or sum(ch.isdigit() for ch in m) < 3:
                continue
            if _TB_STD_PAT.match(m) or _TB_SHEET_PAT.match(m):
                continue
            sc[m] = sc.get(m, 0) + (3 if in_tb else 1)
    if not sc:
        return ""
    return max(sorted(sc.keys()), key=lambda k: (sc[k], len(k)))


def _detect_frames_by_titleblock(prepared):
    """无图框块时按「标题栏矩形」逐框切分 → 与 detect_frames 同构的帧列表；失败返回 []。

    只在 detect_frames 认不出图框块时调用（见 _analyze_impl ②d），把「画出来的
    图纸外框 + 普通 TEXT 标题栏」的图纸也切成 1 框 = 1 图纸，下游多产品/按框出图/
    图号命名全链路照常工作。"""
    texts = prepared.get("texts") or []
    contours = prepared.get("contours") or []
    if not texts or not contours:
        return []

    # ★ 2026-11-30（SJ酒店1 实测）：标题栏框在图纸空间 Layout1，模型空间另有
    #   48k 偏移的建筑图；旧版把两个布局的轮廓/文字混在一张索引里做包含判定，
    #   且返回帧不带 layout → 出图按 Model 回放，框在图纸空间、图面在模型空间，
    #   矢量裁图全部「裁剪区域为空」→ 逐帧 VLM 0/6 全失败。
    #   这里按布局隔离文字/轮廓分别识别，帧上带 layout，出图按布局回放。
    _layouts = sorted({str(c.get("layout") or "Model") for c in contours})
    if len(_layouts) > 1:
        out = []
        for _lay in _layouts:
            _sub = {
                "texts": [t for t in texts if str(t.get("layout") or "Model") == _lay],
                "contours": [c for c in contours if str(c.get("layout") or "Model") == _lay],
            }
            if not _sub["texts"] or not _sub["contours"]:
                continue
            for _f in (_detect_frames_by_titleblock(_sub) or []):
                _f = dict(_f)
                _f["layout"] = _lay
                out.append(_f)
        return out
    _space = _layouts[0] if _layouts else "Model"
    _tidx = _tb_text_index(texts)          # ★ 一次建索引，下面所有矩形判定共用
    cands = []
    for c in contours:
        if (c.get("kind") or "") != "closed":
            continue
        b = c.get("bbox")
        if not b:
            continue
        w = float(c.get("width") or (b[2] - b[0]))
        h = float(c.get("height") or (b[3] - b[1]))
        a = float(c.get("area") or 0)
        # ★ 2026-11-28（BTT1174 实测）：`area` 是**扣除孔洞后的净面积**。
        #   A1–A5 物料表页的外框是 2520×3564 的闭合矩形，但框内整张表格都是「洞」，
        #   净面积只剩 1.29M / bbox 8.98M = 14%，旧判据 a/(w*h)<0.70 把它们全挡掉，
        #   于是 24 页只认出 19 页（A 系列物料表页永远不进预览、不进 VLM）。
        #   这里改用 profile 的**外轮廓填充率**（面积/bbox 由轮廓 profile 独立算，
        #   fill_ratio=1.0 即真正的矩形外框）；没有 profile 的旧数据才退回净面积。
        _prof_fill = 0.0
        try:
            _prof_fill = float((c.get("profile") or {}).get("fill_ratio") or 0.0)
        except Exception:                              # noqa: BLE001
            _prof_fill = 0.0
        _fill = _prof_fill if _prof_fill > 0 else (a / (w * h) if w * h > 0 else 0.0)
        if w <= 0 or h <= 0 or a <= 0 or _fill < 0.70:
            continue                                   # 异形（L 形/表格线）不配当图框
        r = (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
        if not _is_field_frame(r, texts, index=_tidx):
            continue                                   # 框内无栏位/标记 → 不是图纸框
        cands.append({"rect": r, "area": a,
                      "cx": (r[0] + r[2]) / 2.0, "cy": (r[1] + r[3]) / 2.0})
    if len(cands) < 2:
        return []                                      # 0/1 个候选交给单产品/聚类老路径更稳

    def _in(r, x, y):
        return r[0] <= x <= r[2] and r[1] <= y <= r[3]

    # ★ 2026-11-17（用户实报「1609 个框、单框 128s」的根因修复）：
    #   「框内有栏位即图框」这个宽口径会把**排版图的分格线**全收进来。
    #   实测 YD108B（43MB CAXA 排版图）：preprocess 出 24062 条闭合轮廓 →
    #   9021 个候选过判据，宽中位 **0.92 绘图单位（不到一个字高）**，
    #   一路进 frames → products 也变 1609 → 出图「0/1609、单框 128s」。
    #   这里加两道**纯几何尺规**（不动已有判据、不猜内容）：
    #     ① 绝对下限：宽 ≥ _FRAME_MIN_W 且 高 ≥ _FRAME_MIN_H（与块判定同一常量口径）；
    #        长宽比落在 _FRAME_ASPECT_LO..HI（A 系列 0.707/1.414；条状栏位/格线 ≥3 全挡）；
    #     ② 相对下限：面积 < 最大候选面积的 1/40 直接丢
    #        （A0 与 A4 只差 20 倍，真册子永不误伤；分格/修订格是 10^3 级别的差）。
    def _plausible_sheet(r):
        w = r[2] - r[0]
        h = r[3] - r[1]
        if w < _FRAME_MIN_W or h < _FRAME_MIN_H:
            return False
        lo, hi = (w, h) if w <= h else (h, w)
        ar = (hi / lo) if lo > 0 else 0.0
        return _FRAME_ASPECT_LO <= ar <= _FRAME_ASPECT_HI

    def _size_gate(cands_in):
        """① + ② 两级尺规；返回 (保留列表, 丢弃数)。"""
        _n0 = len(cands_in)
        out = [c for c in cands_in if _plausible_sheet(c["rect"])]
        if not out:
            return out, _n0
        _amax = max(c["area"] for c in out)
        out = [c for c in out if c["area"] >= _amax / 40.0]
        return out, _n0 - len(out)

    # ② 拼版带框：框住 ≥2 个其它候选中心、且宽 ≥0.8×全图文字 x 跨度 → 整行外框，剔除。
    #    （001 (1).dwg 实测：两条 20797×5319 的拼版带各框住 9 张图纸，靠这条剔掉。
    #      单张大图的图框不会同时满足「近全宽 + 框内还有别的候选框」两个条件——
    #      多张图纸必然左右并排，单框占不满全宽；不误伤。）
    _xs = [t["pos"][0] for t in texts
           if (t.get("pos") or [None])[0] is not None]
    _span = (max(_xs) - min(_xs)) if len(_xs) >= 2 else 0.0
    sheets = [c for c in cands
              if not (_span > 0
                      and (c["rect"][2] - c["rect"][0]) >= 0.8 * _span
                      and sum(1 for o in cands
                              if o is not c and _in(c["rect"], o["cx"], o["cy"])) >= 2)]
    if len(sheets) < 2:
        return []
    # ★ 2026-11-17 尺规过滤（见 _plausible_sheet / _size_gate 注释）：
    #   排版图的分格线、修订格、明细表格子在这里被挡掉，图框数不虚增。
    sheets, _n_gone = _size_gate(sheets)
    if _n_gone > 0:
        print("[图框] 标题栏兜底尺规：剔除 %d 个分格/碎片框（宽高或长宽比不合图幅，"
              "或面积 < 最大框 1/40）→ 候选 %d 个" % (_n_gone, len(sheets)))
    if len(sheets) < 2:
        return []
    # ③ 嵌套去重（面积降序）：中心落在更大已保留框内 → 标题栏格子/表格单元，丢
    sheets.sort(key=lambda c: -c["area"])
    kept = []
    for c in sheets:
        if any(_in(k["rect"], c["cx"], c["cy"]) for k in kept):
            continue
        kept.append(c)
    if len(kept) < 2:
        return []
    # ④ 无图号的小格子（会签栏/修订格）：面积 < 最大框 1/20 且不是「栏位密集框」→ 丢。
    #   ★ 2026-11-06 放宽：框内栏位密集（≥ _TB_MIN_FIELDS 文字）的框即便小也认作图框
    #     （用户：框内有栏位即图框），不再被相对尺寸一刀切掉。
    amax = max(k["area"] for k in kept)
    kept = [k for k in kept
            if k["area"] >= amax / 20.0
            or _tb_has_drawing_no(k["rect"], texts, _tidx)
            or len(_tb_rect_texts(k["rect"], texts, _tidx)) >= _TB_MIN_FIELDS]
    if len(kept) < 2:
        return []

    # ④b 贴邻微格：某保留框两维都不到更大保留框的 15%、中心又落在其外扩 60% 范围内
    #    → 是相邻大图标题栏的格线碎片（邻图图号文字溢进去才骗过 ④），不是一张图纸。
    #    001 (1).dwg 实测：4 个 70×49 微格贴着 543×379 / 763×532 真图纸躺在缝隙里，
    #    框内「图号」其实是邻图文字。真小图纸（如 A7 配 A1）必有一维 ≥15% 不会误伤。
    #    ★ 2026-11-06 放宽：框内栏位密集（≥ _TB_MIN_FIELDS 文字）的框即便贴邻大图，
    #      也是一张真图纸（用户：框内有栏位即图框），不当微格碎片丢。
    def _drop_tiny(kept):
        out = []
        for r in kept:
            rw = r["rect"][2] - r["rect"][0]
            rh = r["rect"][3] - r["rect"][1]
            n_r = len(_tb_rect_texts(r["rect"], texts, _tidx))
            if n_r >= _TB_MIN_FIELDS:        # 栏位密集 → 真图纸，绝不丢
                out.append(r)
                continue
            junk = False
            for s in kept:
                if s is r:
                    continue
                sw = s["rect"][2] - s["rect"][0]
                sh = s["rect"][3] - s["rect"][1]
                if rw < 0.15 * sw and rh < 0.15 * sh:
                    mx, my = 0.6 * sw, 0.6 * sh
                    if (s["rect"][0] - mx <= r["cx"] <= s["rect"][2] + mx
                            and s["rect"][1] - my <= r["cy"] <= s["rect"][3] + my):
                        junk = True
                        break
            if not junk:
                out.append(r)
        return out
    kept = _drop_tiny(kept)
    if len(kept) < 2:
        return []
    kept.sort(key=lambda k: (k["rect"][0], k["rect"][1]))   # 与 detect_frames 同序
    out = [{"name": "标题栏框", "x0": k["rect"][0], "y0": k["rect"][1],
            "x1": k["rect"][2], "y1": k["rect"][3],
            "layout": _space,
            "pos": [k["rect"][0], k["rect"][1]]} for k in kept]
    # ★ 2026-11-30（SJ酒店1 实测）：A3 图纸常把「图面」和「窄标题栏」画成两个
    #   相邻闭合框（353×277 图面 + 46×83 标题栏）。旧版把窄栏当独立图框 →
    #   产品名读不到、图例栏被当产品、产品数虚增。这里把紧贴大图、含产品名称栏
    #   的窄标题栏并回图面；出图/角色/产品名都按合并后的整张图纸算。
    return _merge_title_strips(out, texts, _tidx)


def _merge_title_strips(frames, texts, index=None):
    """把紧贴大图面的窄标题栏并回该图面（只认含「产品名称/图纸名称」栏的窄框）。"""
    if not frames or len(frames) < 2:
        return list(frames or [])
    _labels = ("产品名称", "產品名稱", "pr.name", "图纸名称", "圖紙名稱",
               "drawing name", "drawing title", "product name")
    _view_words = ("正立面图", "侧立面图", "立面图", "平面图", "剖切面图",
                   "正视图", "侧视图", "front view", "plan view", "section")
    _skip = set()
    out = [dict(f) for f in frames]
    for i, small in enumerate(out):
        if i in _skip:
            continue
        try:
            sw = float(small["x1"]) - float(small["x0"])
            sh = float(small["y1"]) - float(small["y0"])
            sa = sw * sh
        except Exception:                                      # noqa: BLE001
            continue
        if sw <= 0 or sh <= 0:
            continue
        _small_texts = _tb_rect_texts(
            (small["x0"], small["y0"], small["x1"], small["y1"]), texts, index)
        _joined = "".join(str(t.get("text") or t.get("content") or "")
                          for t in _small_texts).lower().replace(" ", "")
        if not any(lab.replace(" ", "") in _joined for lab in _labels):
            continue
        if any(w.replace(" ", "") in _joined for w in _view_words):
            continue                                           # 窄框自身有产品级视图 → 真图纸，不并
        _best, _best_gap = None, None
        for j, big in enumerate(out):
            if i == j or j in _skip:
                continue
            try:
                bw = float(big["x1"]) - float(big["x0"])
                bh = float(big["y1"]) - float(big["y0"])
                ba = bw * bh
            except Exception:                                  # noqa: BLE001
                continue
            if bw <= 0 or bh <= 0 or sa > 0.15 * ba:
                continue
            gap_x = max(float(big["x0"]) - float(small["x1"]),
                        float(small["x0"]) - float(big["x1"]), 0.0)
            gap_y = max(float(big["y0"]) - float(small["y1"]),
                        float(small["y0"]) - float(big["y1"]), 0.0)
            gap = max(gap_x, gap_y)
            if gap > max(4.0, 0.02 * max(bw, bh)):
                continue
            if _best_gap is None or gap < _best_gap:
                _best, _best_gap = j, gap
        if _best is None:
            continue
        big = out[_best]
        big["x0"] = min(float(big["x0"]), float(small["x0"]))
        big["y0"] = min(float(big["y0"]), float(small["y0"]))
        big["x1"] = max(float(big["x1"]), float(small["x1"]))
        big["y1"] = max(float(big["y1"]), float(small["y1"]))
        big["title_strip_merged"] = True
        _skip.add(i)
    return [f for i, f in enumerate(out) if i not in _skip]


def _merge_geometric_frames(frames, tb_frames, iou_drop=0.5):
    """把几何检测出的「框内含栏位的独立框」并回块判定帧（2026-11-06）。

    场景：图纸里的图框是画出来的线（无图框块名），detect_frames 只认到少量块判定帧
    （如 Module Sofa-Seat module.dwg：1 个组件块 EQE + 12 个手绘图框），几何兜底能认出
    那 12 个框但不该覆盖块判定帧、也不该把两者重复计入。

    规则：块判定帧全保留；几何框若与任一已有块帧重叠面积 ≥ min(双方面积) 的 iou_drop
    （默认 50%）则视为「同一张图」跳过（避免普通图框块图纸把同一框重复并入）；
    否则视为独立图框并入。这样普通图纸（几何框与块框重合）行为不变，手绘图框图纸补出缺失帧。
    """
    if not tb_frames:
        return list(frames)
    if not frames:
        return list(tb_frames)
    out = list(frames)
    for g in tb_frames:
        ga = max(0.0, (g["x1"] - g["x0"]) * (g["y1"] - g["y0"]))
        _gl = str(g.get("layout") or "Model")
        dup = False
        for b in frames:
            if str(b.get("layout") or "Model") != _gl:
                continue                       # 不同布局坐标空间不同，不能按 bbox 合并
            ba = max(0.0, (b["x1"] - b["x0"]) * (b["y1"] - b["y0"]))
            if ga <= 0 or ba <= 0:
                continue
            ix0, iy0 = max(g["x0"], b["x0"]), max(g["y0"], b["y0"])
            ix1, iy1 = min(g["x1"], b["x1"]), min(g["y1"], b["y1"])
            if ix1 > ix0 and iy1 > iy0:
                inter = (ix1 - ix0) * (iy1 - iy0)
                if inter / min(ga, ba) > iou_drop:
                    dup = True
                    break
        if not dup:
            out.append(g)
    return out


def _drop_container_frames(frames, min_inner=2):
    """丢掉「把 ≥2 个更细图框整个包住」的容器帧（★ 2026-11-13）。

    YD108B 实测：块判定给 1 帧 = 整张图纸块（$CAXA_FRAM），标题栏矩形又切出 8 帧；
    合并后 9 帧里第 1 帧完全覆盖其余 8 帧 —— 出图要先把整图重画一遍（5.5 万实体、
    24MP、单帧约 200s），再画 8 个局部，同一批内容画了两遍。容器帧不是「一张图纸」，
    它的内容已被内层帧完整覆盖，删掉只省时间、不丢图纸。
    """
    if not frames or len(frames) < 3:
        return list(frames)
    out = []
    for i, a in enumerate(frames):
        try:
            ax0 = float(a.get("x0")); ay0 = float(a.get("y0"))
            ax1 = float(a.get("x1")); ay1 = float(a.get("y1"))
        except Exception:                                # noqa: BLE001
            out.append(a)
            continue
        aa = max(0.0, (ax1 - ax0) * (ay1 - ay0))
        eps = max(1.0, 0.005 * max(ax1 - ax0, ay1 - ay0))
        inner = 0
        for j, b in enumerate(frames):
            if i == j:
                continue
            if str(b.get("layout") or "Model") != str(a.get("layout") or "Model"):
                continue                       # 跨布局坐标不可比较
            try:
                bx0 = float(b.get("x0")); by0 = float(b.get("y0"))
                bx1 = float(b.get("x1")); by1 = float(b.get("y1"))
            except Exception:                            # noqa: BLE001
                continue
            bb = max(0.0, (bx1 - bx0) * (by1 - by0))
            if aa <= 0 or bb <= 0 or bb >= aa * 0.9:
                continue                                 # 不比容器小 → 不是它的内层
            # 判据用「内层帧的中心点落在容器内」而不是严格四边包含：
            # 块定义帧与几何帧的边界常差几毫米（pad / 块基点），四边判据会永远不命中。
            cx = (bx0 + bx1) * 0.5
            cy = (by0 + by1) * 0.5
            if ax0 - eps <= cx <= ax1 + eps and ay0 - eps <= cy <= ay1 + eps:
                inner += 1
                if inner >= min_inner:
                    break
        if inner < min_inner:
            out.append(a)
    return out


def _drop_oversized_frames(frames, ratio=20.0, cover=0.30, min_keep=2):
    """丢掉「尺度异常」的整图纸容器帧（★ 2026-11-14）。

    YD108B 实测：块判定给出 1 个「整张图纸块」帧，bbox 148500×105000mm
    （A3 应为 420×297mm，块参照被放大约 353 倍），框内图元 55514 个 ≈ 整图全量；
    标题栏矩形又切出 8 个正常框。9 帧里这一帧等于把全图重复画一遍 ——
    单帧出图实测 521s（5826×4120），9 帧 ≈ 78 分钟，是「解析超级久」的主因。

    `_drop_container_frames` 只按「内层帧中心点落在容器内」判，该样本这 8 个框
    与块帧不在同一区域（中心不在内）→ 剔不掉，必须另加尺度判据。

    判据（三条同时满足才剔，避免误伤真大图）：
      1) 最长边 > 同批框中位最长边 × ratio(默认 20)：真实拼版里 A0(1189) 对 A3(420)
         只有 2.8 倍、A0 对 A4(297) 4 倍，远不触发；只有「图纸块被缩放/整图块」才过。
      2) 面积 ≥ 全批外接包围盒面积 × cover(默认 30%)：容器帧必然覆盖大幅面。
      3) 剔完至少保留 min_keep 帧：只有一帧时原样返回，保留单产品老行为。
    """
    try:
        fr = [f for f in (frames or []) if f]
    except Exception:                                    # noqa: BLE001
        return list(frames or [])
    if len(fr) < 3:
        return list(fr)

    def _drop_group(_group):
        if len(_group) < 3:
            return list(_group)
        _geo = []
        for f in _group:
            try:
                x0 = float(f.get("x0")); y0 = float(f.get("y0"))
                x1 = float(f.get("x1")); y1 = float(f.get("y1"))
            except Exception:                                # noqa: BLE001
                return list(_group)                          # 结构异常 → 不动，交老逻辑
            w = abs(x1 - x0); h = abs(y1 - y0)
            _geo.append((f, w, h, max(w, h), w * h))
        if not _geo:
            return list(_group)
        _longest = sorted(g[3] for g in _geo)
        _med = _longest[len(_longest) // 2]
        if _med <= 0:
            return list(_group)
        _thr = _med * float(ratio)
        _bx0 = min(float(f.get("x0")) for f, *_ in _geo)
        _by0 = min(float(f.get("y0")) for f, *_ in _geo)
        _bx1 = max(float(f.get("x1")) for f, *_ in _geo)
        _by1 = max(float(f.get("y1")) for f, *_ in _geo)
        _ball = max(1e-9, (_bx1 - _bx0) * (_by1 - _by0))
        _out = []
        for f, w, h, lg, a in _geo:
            if lg > _thr and a >= cover * _ball:
                continue                                     # 尺度异常的整图纸容器帧 → 剔
            _out.append(f)
        if len(_out) < max(2, int(min_keep)):
            return list(_group)                              # 剔过头 → 该布局整体不动
        return _out

    # 不同布局坐标空间不可比较（Model 的整图纸块不能把 Layout1 的正常图框比没）
    _groups = {}
    for f in fr:
        _groups.setdefault(str(f.get("layout") or "Model"), []).append(f)
    out = []
    for _lay in sorted(_groups):
        out.extend(_drop_group(_groups[_lay]))
    if len(out) < 2:
        return list(fr)
    return out


def _is_frame_block_size(w, h, min_w=_FRAME_MIN_W, min_h=_FRAME_MIN_H):
    """图框块尺寸判定：绝对尺寸下限 + 长宽比窗口（挡会签栏/条状表格块）。

    为什么不能只用尺寸阈值（2026-10-12 实测踩坑）：收 74×52 的小 A4 框要把
    阈值压到 40×25，但会签栏 442×30 也会过（h=30 ≥ 25）；把 h 抬到 200 又会签栏
    挡住了，小框又全丢。长宽比是分水岭：真图框全是 A 系列比例（0.707/1.414），
    会签栏/表格条全是超长条（≥3.9）。两个条件同时用才两头都顾住。
    """
    if w is None or h is None or w < min_w or h < min_h:
        return False
    lo, hi = (w, h) if w <= h else (h, w)
    ar = hi / lo if lo > 0 else 0.0
    return _FRAME_ASPECT_LO <= ar <= _FRAME_ASPECT_HI


def _detect_frames_by_sheet_block(doc):
    """无图框块图纸 → 按「同名重复的大 INSERT 块 = 一整张图纸」切框（2026-10-29）。

    口径与实现见 backend/cad_sheet_frames（纯计算模块，图框快扫也复用同一份）。
    这里只负责把 ezdxf 的模型空间摊成它的输入：
      · INSERT  → {name, 包围盒, 插入点}（跳过匿名块 *U… 与带 ATTRIB 的块：
                  前者是标注/图案填充的匿名实体，后者是明细行/标题栏块）；
      · TEXT/MTEXT → {text, 插入点}（只在图纸顶部带里取产品名）。

    为什么只在 detect_frames 认不出任何图框时才走：本层是**兜底**，
    正常图纸（有图框块）一律按图框块走，口径不变。
    实测 WPDZ-2022-12.28整装图纸订单.dwg：12 个 sdada 块 → 6 个产品框。
    """
    try:
        from backend import cad_sheet_frames as _SF
    except Exception:                                        # noqa: BLE001
        return []
    if not _SF.enabled():
        return []
    from ezdxf import bbox as _ezbbox
    items, texts = [], []
    try:
        _seen = 0
        for e in doc.modelspace():
            _seen += 1
            if not (_seen & 1023):
                _cx.check_cancelled()
            t = e.dxftype()
            if t == "INSERT":
                nm = str(e.dxf.name or "")
                if not nm or nm.startswith("*"):
                    continue
                try:
                    if len(e.attribs):
                        continue                 # 明细行/标题栏块：有属性，不是图纸模板
                except Exception:                # noqa: BLE001
                    pass
                try:
                    bb = _ezbbox.extents([e])
                    if not bb.has_data:
                        continue
                except Exception:                # noqa: BLE001
                    continue
                items.append({"name": nm,
                              "x0": float(bb.extmin.x), "y0": float(bb.extmin.y),
                              "x1": float(bb.extmax.x), "y1": float(bb.extmax.y),
                              "pos": [float(e.dxf.insert.x), float(e.dxf.insert.y)]})
            elif t in ("TEXT", "MTEXT"):
                try:
                    s = (e.dxf.text if t == "TEXT" else e.text) or ""
                    pos = e.dxf.insert
                    texts.append({"text": str(s).strip(),
                                  "pos": [float(pos.x), float(pos.y)]})
                except Exception:                # noqa: BLE001
                    continue
    except InterruptedError:
        raise
    except Exception:                                        # noqa: BLE001
        return []
    try:
        return _SF.detect_sheet_frames(items, texts)
    except Exception as e:                                   # noqa: BLE001
        print("[图框] 整张图纸块识别异常（退回视图聚类）：%s: %s"
              % (type(e).__name__, str(e)[:80]))
        return []


def detect_residual_frames(doc, frames, min_w=1000.0, min_h=600.0,
                           cell=1200.0, max_cand=6, min_pts=100, max_aspect=8.0):
    """双遍检测（第二遍）：找出**没有被任何已有图框覆盖**的散线候选框。

    ## 为什么需要这一遍

    `detect_frames` 只认「INSERT 块名匹配 图框」的框。亚振实测数据层有 14 个
    `2026新图框1` 块实例，而用户确认图纸上共 **15 个图框** —— 第 15 个是**散线画**
    出来的（不是块），块名匹配法永远认不出，那一张图上的产品就整张丢失。

    这是最伤的漏项：漏一个框 = 漏一个产品，且下游完全不知道自己漏了。
    「先找大区域、再抓漏掉的小区域」正是文档布局分析里的双遍做法。

    ## 为什么只报告、不自动并入

    自动并入会把「图外说明栏 / 明细表残留 / 大样图」误当产品框，凭空多出假产品 ——
    用户口径：**判据错误导致的假改善比不改善更糟**。所以这里只产出候选，由调用方
    决定是否交人工确认（`out["residual_frames"]`），默认不改变产品路径。

    ## 判据（每条都为了压掉一类误报）

    · 点位来自 LINE/LWPOLYLINE 顶点，**排除落在已有框内的点**（那些已被认领）；
    · 网格聚簇（cell≈1200 绘图单位）后，每簇端点 ≥ min_pts（一整个视图的线条
      远不止 100 条，零星标注/文字簇进不来）；
    · bbox 宽高各自过 min_w/min_h（**默认 1000×600，不是块图框的 40×25**：
      散线画的是一整张图，不会只有几十单位大；实测 223×50 的文字簇正是这样被挡掉的）；
    · 宽高比超过 8:1 丢弃（长条是表格线/会签栏，不是图幅）；
    · 与任何已有框的**面积重叠比 > 0.3 直接丢弃**（那是同一张图的边框线，不是新框）。

    ⚠ 不要用「贴图纸最左沿就丢」这类判据：实测亚振图纸的实体范围（x 到 -99690）
    远大于图框范围（x ≥ 100020），拿"图框最左沿"当图纸边界会把**真正的第 15 张图**
    （x[92002,99976]）当成外边框丢掉 —— 判据错误造成的假改善比不改善更糟。

    返回 [{name, x0, y0, x1, y1, pos, inferred: True, n_line, n_text}]，按面积降序。
    `n_text` 是**证据**不是判据：0 条文字的多半是说明栏/大样图，成批文字才像一张真图。
    """
    if not frames or doc is None:
        return []
    min_w = _FRAME_MIN_W if min_w is None else float(min_w)
    min_h = _FRAME_MIN_H if min_h is None else float(min_h)
    # —— 第一遍已有框的覆盖范围 ——
    _boxes = []
    for f in frames:
        try:
            _boxes.append((min(f["x0"], f["x1"]), min(f["y0"], f["y1"]),
                           max(f["x0"], f["x1"]), max(f["y0"], f["y1"])))
        except (KeyError, TypeError, ValueError):
            continue

    def _inside_known(x, y, pad=1.0):
        for x0, y0, x1, y1 in _boxes:
            if x0 - pad <= x <= x1 + pad and y0 - pad <= y <= y1 + pad:
                return True
        return False

    # —— 收集未被认领的线条端点 ——
    # ★ 2026-11-17：同时收集文字点。只有几何没有文字的区域，多半是说明栏/大样图；
    #   有几何 + 成批文字才是「一张图」。n_text 作为候选框的证据一起返回，
    #   让人/前端能据此判断，而不是只看到一个空框。
    pts, _tpts = [], []
    try:
        for e in doc.modelspace():
            t = e.dxftype()
            if t == "LINE":
                try:
                    pts.append((float(e.dxf.start.x), float(e.dxf.start.y)))
                    pts.append((float(e.dxf.end.x), float(e.dxf.end.y)))
                except Exception:                            # noqa: BLE001
                    continue
            elif t in ("LWPOLYLINE", "POLYLINE"):
                try:
                    for p in e.get_points("xy") if t == "LWPOLYLINE" else e.points():
                        pts.append((float(p[0]), float(p[1])))
                except Exception:                            # noqa: BLE001
                    continue
            elif t in ("TEXT", "MTEXT"):
                try:
                    _ins = e.dxf.insert
                    _tpts.append((float(_ins.x), float(_ins.y)))
                except Exception:                            # noqa: BLE001
                    continue
    except InterruptedError:
        raise
    except Exception:                                        # noqa: BLE001
        return []
    pts = [(x, y) for x, y in pts if not _inside_known(x, y)]
    if len(pts) < min_pts:
        return []                          # 剩余点太少，不可能是"漏画的一整张图"

    # —— 网格聚簇 ——
    _bins = {}
    for x, y in pts:
        _bins.setdefault((int(x // cell), int(y // cell)), []).append((x, y))
    # 相邻格合并（单格切开会把一簇拆成两半）
    _cells = set(_bins)
    _groups, _seen = [], set()
    for c in _cells:
        if c in _seen:
            continue
        stack, grp = [c], set()
        while stack:
            cc = stack.pop()
            if cc in _seen or cc not in _cells:
                continue
            _seen.add(cc)
            grp.add(cc)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    stack.append((cc[0] + dx, cc[1] + dy))
        _groups.append(grp)
    # —— 每簇成框判定 ——
    out = []
    for grp in _groups:
        ps = []
        for c in grp:
            ps.extend(_bins.get(c) or [])
        if len(ps) < min_pts:              # 线条太少：单根线/零星标注，不成框
            continue
        xs = [p[0] for p in ps]
        ys = [p[1] for p in ps]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        w, h = x1 - x0, y1 - y0
        if w < min_w or h < min_h:
            continue
        if w > h * max_aspect or h > w * max_aspect:
            continue                       # 长条：表格线/会签栏，不是图幅
        # 与已有框重叠太多 → 那是同图的边框线，不是新框
        _covered = False
        for bx0, by0, bx1, by1 in _boxes:
            _ix = max(0.0, min(x1, bx1) - max(x0, bx0))
            _iy = max(0.0, min(y1, by1) - max(y0, by0))
            if (_ix * _iy) / max(w * h, 1.0) > 0.3:
                _covered = True
                break
        if _covered:
            continue
        out.append({"name": "散线候选框", "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                    "pos": [(x0 + x1) / 2.0, (y0 + y1) / 2.0],
                    "inferred": True, "n_line": len(ps),
                    # 框内文字条数：有几何 + 成批文字才像一张真图；0 条多半是说明栏
                    "n_text": sum(1 for tx, ty in _tpts
                                  if x0 - 1 <= tx <= x1 + 1 and y0 - 1 <= ty <= y1 + 1)})
    # 不再按「贴图纸边沿」做裁剪：实测图纸实体范围远大于图框范围，
    # 用图框外沿当边界会误杀真正的第 15 张图（见 docstring）。
    out.sort(key=lambda b: -(b["x1"] - b["x0"]) * (b["y1"] - b["y0"]))
    return out[:max_cand]


def _frame_border_extents(insert, min_w, min_h):
    """取图框块内最大闭合矩形，避免 MTEXT 排版宽度把 bbox 撑到邻图。

    只用于已被块名识别为图框的 INSERT；没有明确矩形则保留原 bbox 路径。
    recursive_decompose 会应用嵌套块的平移/缩放，返回绘图坐标。
    """
    from ezdxf.disassemble import recursive_decompose
    from ezdxf.math import BoundingBox

    best, best_area = None, 0.0
    geometry = []
    for entity in recursive_decompose([insert]):
        kind = entity.dxftype()
        if kind not in ("TEXT", "MTEXT", "ATTRIB", "ATTDEF", "POINT"):
            geometry.append(entity)
        if kind == "LWPOLYLINE" and entity.closed:
            points = list(entity.get_points("xyb"))
        elif kind == "POLYLINE" and entity.is_2d_polyline and entity.is_closed:
            points = [(v.dxf.location.x, v.dxf.location.y, v.dxf.bulge)
                      for v in entity.vertices]
        else:
            continue
        if len(points) == 5 and points[0][:2] == points[-1][:2]:
            points = points[:-1]
        if len(points) != 4 or any(p[2] for p in points):
            continue
        x0, x1 = min(p[0] for p in points), max(p[0] for p in points)
        y0, y1 = min(p[1] for p in points), max(p[1] for p in points)
        w, h = x1 - x0, y1 - y0
        tolerance = max(w, h) * 1e-8
        if w < min_w or h < min_h:
            continue
        corners = {(int(abs(p[0] - x1) < tolerance), int(abs(p[1] - y1) < tolerance))
                   for p in points if min(abs(p[0]-x0), abs(p[0]-x1)) < tolerance
                   and min(abs(p[1]-y0), abs(p[1]-y1)) < tolerance}
        if len(corners) == 4 and w * h > best_area:
            best, best_area = BoundingBox([(x0, y0, 0), (x1, y1, 0)]), w * h
    if best is not None:
        from ezdxf import bbox
        extent = bbox.extents(geometry)
        # 只有标题栏矩形、真正外框由 LINE 绘制时，不得把标题栏误当整张图。
        if extent.has_data:
            width = extent.extmax.x - extent.extmin.x
            height = extent.extmax.y - extent.extmin.y
            if (best.extmax.x - best.extmin.x < width * .95
                    or best.extmax.y - best.extmin.y < height * .95):
                return None
    return best


def detect_frames(dxf_path, min_w=_FRAME_MIN_W, min_h=_FRAME_MIN_H, doc=None):
    """识别图纸里所有图框块并算其包围盒 → 一张图框 = 一张图纸。

    返回 [{name, x0, y0, x1, y1, pos}]，按 (x0, y0) 排序。
    读不到 DXF / 无图框 → 返回空 list（调用方退化为单产品，行为与旧版一致）。

    doc= —— 传入**已经解析好的 ezdxf doc**，跳过 readfile。
      analyze() 里的调用顺序是 read_cad() → detect_frames()，两次都读同一份
      24MB 的 DXF，实测第二次白烧 4.8s。由 read_cad(return_doc=True) 把 doc
      顺手带出来即可（用完调用方负责释放，不常驻）。

    ★ 2026-11-17（用户口径「轮廓识别与分析一次性完成并缓存结果」）：
      doc 为 None 的自读路径加**进程内记忆**（源文件指纹 + 阈值 + 作废框开关），
      同一张图纸在一次解析里被多处调用（解析层、按需出图、图框候选列表）时只扫一遍。
      命中返回**逐框深拷贝**：调用方会往帧 dict 里塞 void/title/role 之类的键，
      共享同一批对象会让第二次解析读到上一次的脏标。
    """
    _memo_key = None
    if doc is None:
        if not dxf_path or not os.path.exists(dxf_path):
            return []
        try:
            _st = os.stat(dxf_path)
            _void_flag = False
            try:
                from backend import cad_void_frames as _CVF0
                _void_flag = bool(_CVF0.enabled())
            except Exception:                                # noqa: BLE001
                _void_flag = False
            _memo_key = (os.path.abspath(str(dxf_path)), int(_st.st_mtime_ns),
                         int(_st.st_size), float(min_w), float(min_h), _void_flag)
            _hit = _DETECT_MEMO.get(_memo_key)
            if _hit is not None:
                return [dict(f) for f in _hit]
        except Exception:                                    # noqa: BLE001
            _memo_key = None
        _p = resolve_dxf(dxf_path)          # ★ .dwg → DXF（同 list_frame_candidates 的修复）
        if not _p:
            return []
        try:
            import ezdxf
            from ezdxf import bbox as _ezbbox
            doc = ezdxf.readfile(_p)
        except InterruptedError:
            raise                               # 取消穿透（resolve_dxf 的 DWG 转换可被中止）
        except Exception:
            return []
    else:
        try:
            from ezdxf import bbox as _ezbbox
        except Exception:
            return []
    frames = []
    # ★ 2026-10-29 作废框（矩形 + 对角斜线）：框里的旧图框不能再当成一张图纸。
    #   只**打标**（f["void"]=True）不删除 —— 前台图框列表的下标口径必须保持稳定，
    #   列表里少一个框会让用户勾选的序号全部错位。真正出产品时由 extract_multi_products
    #   跳过带标帧（框内图元已在 ①解析层 被剔除，框本身多半已经是空框）。
    _CVF, _void_on = None, False
    try:
        from backend import cad_void_frames as _CVF
        _void_on = bool(_CVF.enabled())
    except Exception:                                        # noqa: BLE001
        _CVF, _void_on = None, False
    _vsegs = []
    try:
        _seen = 0
        for e in doc.modelspace():
            _seen += 1
            if not (_seen & 1023):
                _cx.check_cancelled()
            if _void_on:
                _vs = _CVF.entity_segments(e)
                if _vs:
                    _vsegs.extend(_vs)
            if e.dxftype() != "INSERT":
                continue
            nm = str(e.dxf.name or "")
            if not _FRAME_NAME_RE.search(nm):
                continue
            try:
                bb = _frame_border_extents(e, min_w, min_h) or _ezbbox.extents([e])
                if not bb.has_data:
                    continue
            except Exception:
                continue
            w = float(bb.extmax.x - bb.extmin.x)
            h = float(bb.extmax.y - bb.extmin.y)
            # ★ 2026-11-27（用户实报「32 图才对」）：图框块可被 INSERT 整体缩小
            #   （实测五金图纸 3 个分区框 scale=0.0625/0.125，实际只有 18~37mm），
            #   旧版直接拿缩放后的 bbox 比 min_w/min_h → 这 3 框被当噪框丢掉（32→29）。
            #   按缩放比归一化后再比阈值：块本身是 A4（297×210）就应算有效图框，
            #   返回的 x0/y0/x1/y1 仍是实例真实坐标，出图口径不变。
            try:
                _sx = abs(float(e.dxf.get("xscale", 1.0)) or 1.0)
                _sy = abs(float(e.dxf.get("yscale", 1.0)) or 1.0)
            except Exception:                              # noqa: BLE001 —— 取不到比例按 1
                _sx = _sy = 1.0
            if _sx < 1e-9 or _sy < 1e-9:
                continue
            if w / _sx < min_w or h / _sy < min_h:  # 归一化后判断，排除条状会签栏
                continue
            frames.append({"name": nm,
                           "x0": float(bb.extmin.x), "y0": float(bb.extmin.y),
                           "x1": float(bb.extmax.x), "y1": float(bb.extmax.y),
                           "pos": [float(e.dxf.insert.x), float(e.dxf.insert.y)]})
    except InterruptedError:
        raise
    except Exception:
        return frames
    # ★ 2026-10-29：图框块一个都没有 → 再试「整张图纸块」（同名重复的大 INSERT 块）。
    #   实测 WPDZ-2022-12.28整装图纸订单.dwg：图框是 12 个 sdada 块（块名不含「图框」），
    #   旧链路 0 框 → 退视图聚类 → 8 张局部大样、6 个产品一个都没认出来。
    #   只在 0 框时才走，正常图纸（有图框块）行为完全不变。
    if not frames:
        _sheet_frames = _detect_frames_by_sheet_block(doc)
        if _sheet_frames:
            frames = _sheet_frames
            print("[图框] 无图框块 → 按「整张图纸块」识别 %d 个产品框（%s）"
                  % (len(frames),
                     "、".join(str(f.get("title") or f.get("name") or "?")[:10]
                               for f in frames[:8])))
    if _void_on and _vsegs and frames:
        try:
            _vrects = _CVF.find_void_rects(_vsegs)
        except Exception:                                    # noqa: BLE001
            _vrects = []
        _nv = 0
        for f in frames:
            cx = (f["x0"] + f["x1"]) / 2.0
            cy = (f["y0"] + f["y1"]) / 2.0
            if (_CVF.point_in_any((cx, cy), _vrects)
                    or _CVF.point_in_any(f.get("pos"), _vrects)):
                f["void"] = True
                _nv += 1
        if _nv:
            print("[图框] 作废框（斜线框）内图框 %d 个 → 标记，解析时不出产品" % _nv)
    # ★ 2026-11-30：图框可能来自图纸空间（Layout1）；无 layout 的老路径（块框/
    #   整张图纸块/残余框都扫 modelspace）显式落 Model，出图时按布局分别回放。
    for _f in frames:
        if isinstance(_f, dict):
            _f.setdefault("layout", "Model")
    frames.sort(key=lambda f: (f["x0"], f["y0"]))
    if _memo_key:
        try:
            _DETECT_MEMO[_memo_key] = [dict(f) for f in frames]
            while len(_DETECT_MEMO) > _DETECT_MEMO_MAX:
                _DETECT_MEMO.pop(next(iter(_DETECT_MEMO)))
        except Exception:                                    # noqa: BLE001
            pass
    return frames


# —— 大分区检测（2026-10-12，用户需求：「图框只识别三个大图框，在页面选择；没选就识别全部 dwg」）——
# 一张总图里常用「大闭合矩形 + 大字号标题」圈出功能分区：客户方案 / 方案图纸 / 生产图纸。
# 前台要能按分区勾选（只解析某个分区），不勾选则解析整张 DWG。
#
# 为什么不用面积阈值一刀切：分区大小随图纸缩放变化（A4 拼版 vs 总图），
# 绝对值阈值换个项目就失灵。改为「结构判定」：
#   ① 闭合 4 顶点矩形（顶点面积 ≈ bbox 面积，排除表格线 / 异形闭合）；
#   ② 矩形内含大字号文字（字高 ≥ _ZONE_MIN_TEXT_H）——分区标题只会写在分区里；
#   ③ 去嵌套：被另一个命中矩形包住的不是分区（表格单元格就这么出局，
#      实测 A项目图纸 客户方案区内 8 个 3681×2603 的表格单元格全部正确排除）。
_ZONE_MIN_TEXT_H = 150.0
_ZONE_FILL_RATIO = 0.95
_ZONE_MAX_N = 8


def _poly_area(pts):
    """鞋带公式算多边形面积（顶点坐标 [(x, y), ...]）。
    ★ 2026-10-20 去重（通用区）：正文见 common/geom_utils.poly_area；本函数为薄包装委托。"""
    from common.geom_utils import poly_area as _impl
    return _impl(pts)


def detect_zones(dxf_path, doc=None, frames=None, min_text_h=_ZONE_MIN_TEXT_H):
    """识别「大分区」——总图里用大闭合矩形圈出的功能分区。

    返回 [{i, name, x0, y0, x1, y1, area, frame_indices, frame_count, text_count}]，
    按从左到右（x0, y0）排序，i 即前台勾选用的下标（与 /api/cad/frames 输出同源，两次调用结果稳定）。

    frames= 传 detect_frames / list_frame_candidates 的全量结果，用来算每个分区
            内含几张标准图框；分区内没有标准图框（如纯表格+无图框图纸的客户方案区）
            → frame_indices 为空，由调用方决定造虚拟图框还是跳过。

    doc= 传入已解析的 ezdxf doc 时跳过 readfile（与 detect_frames 同口径，省一次 24MB 解析）。
    """
    if doc is None:
        if not dxf_path or not os.path.exists(dxf_path):
            return []
        _p = resolve_dxf(dxf_path)
        if not _p:
            return []
        try:
            import ezdxf
            doc = ezdxf.readfile(_p)
        except InterruptedError:
            raise                               # 取消穿透
        except Exception:
            return []

    rects = []       # (area, x0, y0, x1, y1)
    big_texts = []   # (x, y, height, text)
    try:
        _seen = 0
        for e in doc.modelspace():
            _seen += 1
            if not (_seen & 1023):
                _cx.check_cancelled()
            et = e.dxftype()
            if et in ("LWPOLYLINE", "POLYLINE"):
                try:
                    if et == "LWPOLYLINE":
                        pts = [(p[0], p[1]) for p in e.get_points()]
                    else:
                        pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices]
                except Exception:
                    continue
                if len(pts) != 4:
                    continue
                try:
                    if not e.closed:
                        continue
                except Exception:
                    continue
                a = _poly_area(pts)
                if a <= 0:
                    continue
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                x0, x1 = min(xs), max(xs)
                y0, y1 = min(ys), max(ys)
                bw, bh = x1 - x0, y1 - y0
                if bw <= 0 or bh <= 0:
                    continue
                if a / (bw * bh) < _ZONE_FILL_RATIO:   # 异形闭合（表格线/L 形）排除
                    continue
                rects.append((a, x0, y0, x1, y1))
            elif et in ("TEXT", "MTEXT"):
                try:
                    h = float(e.dxf.height) if et == "TEXT" else float(e.dxf.char_height)
                except Exception:
                    continue
                if h < min_text_h:
                    continue
                try:
                    ins = e.dxf.insert
                    _tx = str(e.dxf.text) if et == "TEXT" else str(e.text or "")
                    big_texts.append((float(ins.x), float(ins.y), h, _tx.strip()))
                except Exception:
                    continue
    except InterruptedError:
        raise
    except Exception:
        return []

    if not rects or not big_texts:
        return []

    # 每个矩形：找内含大字号文字当分区标题；没有标题的不是分区
    hits = []
    for a, x0, y0, x1, y1 in rects:
        inside = [t for t in big_texts if x0 <= t[0] <= x1 and y0 <= t[1] <= y1]
        if not inside:
            continue
        # 标题取字高最大的；并列时取最靠上（y 大）的
        inside.sort(key=lambda t: (-t[2], -t[1]))
        hits.append({"area": a, "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                     "name": inside[0][3] or "未命名分区",
                     "text_count": len(inside)})

    # 去嵌套：按面积从大到小，中心点落在已收录矩形里的不是分区
    hits.sort(key=lambda z: -z["area"])
    kept = []
    for z in hits:
        cx, cy = (z["x0"] + z["x1"]) / 2.0, (z["y0"] + z["y1"]) / 2.0
        if any(k["x0"] <= cx <= k["x1"] and k["y0"] <= cy <= k["y1"] for k in kept):
            continue
        kept.append(z)
        if len(kept) >= _ZONE_MAX_N:
            break

    # 区内标准图框（中心点归属，与 _frame_index_of 同口径）
    frames = frames or []
    out = []
    for z in kept:
        fis = []
        for i, f in enumerate(frames):
            cx = (f["x0"] + f["x1"]) / 2.0
            cy = (f["y0"] + f["y1"]) / 2.0
            if z["x0"] <= cx <= z["x1"] and z["y0"] <= cy <= z["y1"]:
                fis.append(i)
        out.append({"i": len(out), "name": z["name"], "x0": z["x0"], "y0": z["y0"],
                    "x1": z["x1"], "y1": z["y1"], "area": z["area"],
                    "frame_indices": fis, "frame_count": len(fis),
                    "text_count": z["text_count"]})
    # 展示顺序：从左到右（总图分区习惯：客户方案 → 方案图纸 → 生产图纸）
    out.sort(key=lambda z: (z["x0"], z["y0"]))
    for i, z in enumerate(out):
        z["i"] = i
    return out


def _raw_ent_point(it):
    """取 raw 图元 dict 的代表点（分区归属判定用）。取不到返回 None（保守保留）。"""
    p = it.get("pos")
    if p:
        return (p[0], p[1])
    c = it.get("center")
    if c:
        return (c[0], c[1])
    s, e = it.get("start"), it.get("end")
    if s and e:
        return ((s[0] + e[0]) / 2.0, (s[1] + e[1]) / 2.0)
    pts = it.get("points")
    if pts:
        return (sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts))
    return None


def filter_raw_by_zones(raw, zones):
    """按大分区**剔除矢量元素**：只保留落在选中分区内的图元（lines/circles/arcs/
    polylines/texts/dims/leaders/inserts 七类原始实体，原地过滤）。

    为什么必须在 read_cad 之后、preprocess 之前做（2026-10-12 用户需求：
    「不需要解析客户方案和方案图纸，只不过我需要剔除这些矢量元素」）：
      ② 预处理（辅助层过滤/轮廓成环/标注绑定/视图聚类）、②b 属性块直读、
      标题栏元数据提取，全部从 raw 这些列表出发 —— 在源头剔掉别区矢量，
      选中分区的解析才不会被污染（轮廓混进别区线条、属性块多读几十行、
      标题栏被别区覆盖、聚类把别区视图算进来）。等 extract_multi_products
      之后再裁框就太晚了：几何和属性早已经污染完。

    ⚠ 2026-10-16 起主路径已改为 read_cad(zone_indices=…)：分区剔除下沉到**解析层**，
      实体在抽取前就被跳过（少解析数据，详见 _read_cad_zones / _ent_repr_point）。
      本函数保留为**备用/兼容路径**（手上只有 raw、需要就地再剔一次的场景），
      口径与解析层过滤完全一致 —— 两者都用同一个代表点定义。

    代表点取不到的图元保守保留（宁可多留，不可错杀）。
    返回 {图元类型: 剔除条数} 供打点/日志。
    """
    if not zones:
        return {}
    zs = [(z["x0"], z["y0"], z["x1"], z["y1"]) for z in zones]

    def _keep(it):
        p = _raw_ent_point(it)
        if p is None:
            return True
        return any(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for x0, y0, x1, y1 in zs)

    dropped = {}
    for key in ("lines", "circles", "arcs", "polylines", "texts", "dims", "leaders", "inserts"):
        lst = raw.get(key)
        if not lst:
            continue
        kept = [it for it in lst if _keep(it)]
        dropped[key] = len(lst) - len(kept)
        raw[key] = kept
    raw["zone_filtered"] = {"zones": [str(z.get("name") or "") for z in zones],
                            "dropped": dropped}
    return dropped


def _frame_index_of(frames, x, y):
    """点落在哪个图框内；多个命中时取面积最小的那个（防大框吞小框）。"""
    if x is None or y is None:
        return None
    best = None
    for i, f in enumerate(frames):
        if f["x0"] <= x <= f["x1"] and f["y0"] <= y <= f["y1"]:
            a = (f["x1"] - f["x0"]) * (f["y1"] - f["y0"])
            if best is None or a < best[1]:
                best = (i, a)
    return best[0] if best else None


def assign_to_frames(prepared, frames):
    """把 blocks / texts / dims / contours 按坐标归属到各图框（都有 pos 字段）。

    contours 没有 pos，用 bbox 中心归框 —— 轮廓是「量尺寸」的输入，
    归错框就会把 A 图的板件尺寸算到 B 图头上。
    """
    buckets = [{"frame": f, "blocks": [], "texts": [], "dims": [], "contours": []} for f in frames]
    for key in ("blocks", "texts", "dims"):
        for it in (prepared.get(key) or []):
            p = it.get("pos") or [None, None]
            i = _frame_index_of(frames, p[0], p[1])
            if i is not None:
                buckets[i][key].append(it)
    for c in (prepared.get("contours") or []):
        b = c.get("bbox")
        if not b:
            continue
        i = _frame_index_of(frames, (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)
        if i is not None:
            buckets[i]["contours"].append(c)
    return buckets


# —— 图框内「主体视图」外形尺寸（2026-10-10 新增，ERP 重量对账标定过）——
# 为什么必须做：明细表 ATTRIB 里**没有尺寸字段**（实测 A项目图纸 54 行明细只有 14 行
# 有 spec，且全是标准件规格），自制板件的长宽厚只能从图面几何取。
#
# ★ 关键选择：用 preprocess 产出的 contours（polygonize 后的闭合环），**不用** INSERT
#   的 virtual_entities。后者会把明细表/标题栏块的线条也算进来 —— 实测同一张下料图
#   主体高度被明细表撑到 184.8mm（真值 40mm），重量偏差 +315%。
#   INSERT 不展开 → 表格类块天然被排除，这一步省掉了大量洗数据的工作。
#
# ★ gap_ratio 标定：A项目图纸 7 个 ERP 已知重量的锚点，0.01 命中 6 个（|偏差|≤5%），
#   0.02~0.08 只命中 5 个（多视图没切开）。故默认 0.01。
_OUTLINE_GAP_RATIO = 0.01


def _cluster_intervals(intervals, gap):
    """把区间按间隙切成簇（投影间隙 > gap 就断开）→ [(a, b, n)]。"""
    iv = sorted(intervals)
    if not iv:
        return []
    cl = [[iv[0][0], iv[0][1], 1]]
    for a, b in iv[1:]:
        cur = cl[-1]
        if a - cur[1] > gap:
            cl.append([a, b, 1])
        else:
            cur[1] = max(cur[1], b)
            cur[2] += 1
    return [(c[0], c[1], c[2]) for c in cl]


def frame_outline(contours, frame, gap_ratio=_OUTLINE_GAP_RATIO):
    """取图框内「主体视图」的外形尺寸 L×W（mm）。

    做法（已用 ERP 重量对账标定）：
      ① 按投影间隙把图框内几何切成视图簇（x/y 各切一次）；
      ② 网格统计，取**实体最多的那个单元格** —— 它就是主视图；
      ③ 该单元格内所有实体的并集包围盒 → L = max(w,h)，W = min(w,h)。

    取不到（图框内没有几何）→ 返回 None，调用方标「缺尺寸」而不是静默给 0。
    """
    if not contours or not frame:
        return None
    ents = []
    for c in contours:
        b = c.get("bbox")
        if not b:
            continue
        # 第 5 位带原始轮廓 dict（异形件要取真实点集/面积），前 4 位仍是 bbox
        ents.append((b[0], b[1], b[2], b[3], c))
    if not ents:
        return None
    fw = float(frame["x1"] - frame["x0"])
    fh = float(frame["y1"] - frame["y0"])
    gx, gy = fw * gap_ratio, fh * gap_ratio
    cx = _cluster_intervals([(e[0], e[2]) for e in ents], gx)
    cy = _cluster_intervals([(e[1], e[3]) for e in ents], gy)
    grid = {}
    for e in ents:
        mx, my = (e[0] + e[2]) / 2.0, (e[1] + e[3]) / 2.0
        ix = next((i for i, c in enumerate(cx) if c[0] <= mx <= c[1]), 0)
        iy = next((i for i, c in enumerate(cy) if c[0] <= my <= c[1]), 0)
        grid.setdefault((ix, iy), []).append(e)
    if not grid:
        return None
    cell = max(grid.values(), key=len)
    xs = [v for r in cell for v in (r[0], r[2])]
    ys = [v for r in cell for v in (r[1], r[3])]
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    L, W = round(max(w, h), 1), round(min(w, h), 1)
    # 有效性：主视图不可能撑满整个图框（撑满说明取到了图框线/多视图没切开），
    # 也不可能窄于 5mm（那是板厚或倒角被当成了宽度）。
    out = {"L": L, "W": W, "fw": round(fw, 1), "fh": round(fh, 1),
           "valid": bool(L <= 0.85 * fw and W <= 0.85 * fh and W >= 5.0),
           "nview": len(grid), "nent": len(cell), "ntotal": len(ents)}
    # ★ 2026-10-30（异形件）：主视图若是一个**单独的异形轮廓**（L/U/弧），把真实
    #   点集与轮廓面积一并带出。L/W 仍是包围盒尺寸（规格/套裁/占位要用它），
    #   轮廓面积只用于算料与 3D —— 两个口径并存，互不顶替。
    _pf = _main_view_profile(cell, w, h)
    if _pf:
        out["profile"] = _pf
        out["area_mm2"] = _pf.get("area_mm2")
        out["fill_ratio"] = _pf.get("fill_ratio")
        out["shape_kind"] = _pf.get("shape_kind")
    return out


def _main_view_profile(cell, w, h):
    """主视图簇 → 真实轮廓（仅在「有且仅有一个轮廓占满主视图」时返回）。

    主视图里常叠着多块板/多条标注线；那种情况没有「整张图的一个形状」，
    返回 None 让调用方保持纯包围盒口径 —— 绝不拿某个部件的形状顶整个装配体。
    """
    try:
        from common.part_profile import is_irregular
    except Exception:                                        # noqa: BLE001
        return None
    cands = []
    for e in cell:
        if len(e) < 5 or not isinstance(e[4], dict):
            continue
        pf = e[4].get("profile")
        if isinstance(pf, dict) and pf.get("points"):
            cands.append(e)
    if not cands:
        return None
    best = max(cands, key=lambda e: float(e[4].get("area") or 0.0))
    bb = best[4].get("bbox") or []
    if len(bb) < 4 or w <= 0 or h <= 0:
        return None
    bw, bh = float(bb[2]) - float(bb[0]), float(bb[3]) - float(bb[1])
    # 轮廓包围盒必须≈主视图包围盒（2% 容差）：差得多说明主视图里还有别的部件，
    # 这个轮廓只是其中一个 —— 不是「整张主视图的形状」。
    if abs(max(bw, bh) - max(w, h)) > 0.02 * max(w, h) \
            or abs(min(bw, bh) - min(w, h)) > 0.02 * max(w, h):
        return None
    pf = best[4].get("profile")
    return pf if is_irregular(pf) else None


# —— 板厚：图纸文本里的 T=14 / δ5 / 板厚5 / THICK=5 ——
# 只能从图面文本或 ERP 规格取。**不能取标注最小值**（会拿到倒角/圆角尺寸，实测差 3~11 倍）。
_THICK_PATS = (
    re.compile(r"(?:^|[^A-Za-z])T\s*[=＝:：]\s*(\d+(?:\.\d+)?)"),
    re.compile(r"δ\s*(\d+(?:\.\d+)?)"),
    re.compile(r"(?:板厚|厚度)\s*[=＝:：]?\s*(\d+(?:\.\d+)?)"),
    re.compile(r"\bTH(?:ICK)?\s*[=＝:：]\s*(\d+(?:\.\d+)?)", re.I),
)


def frame_thickness(texts, dims=None):
    """从图框文本里抠板厚(mm)；抠不到返回 None（宁可标缺，也不猜）。"""
    for t in texts or []:
        s = str(t or "")
        for pat in _THICK_PATS:
            m = pat.search(s)
            if m:
                try:
                    v = float(m.group(1))
                except Exception:
                    continue
                # 板厚合理区间 0.3~60mm，超出多半是匹配到了别的东西（如 T=2024 日期）
                if 0.3 <= v <= 60:
                    return round(v, 2)
    return None


# 标题栏「键=值 / 键：值」关键字 → 元字段映射（2026-10-21 新增：覆盖块内 MTEXT 标题栏，
# 如本图「源氏图框」的 产品编号/产品名称/材料 是硬编码 MTEXT，无 ATTRIB → 旧逻辑读不到）。
_TITLE_TEXT_KEYS = [
    ("drawing_no", ("产品编号", "图号", "代号", "编号", "图 号",
                    "圖紙編號", "图纸编号", "檔案號", "DRAWING NUMBER",
                    "DRAWING NO", "DWG NO")),
    ("name", ("产品名称", "產品名稱", "名称", "图纸名称", "圖紙名稱",
              "DRAWING NAME", "DRAWING TITLE", "PRODUCT NAME")),
    ("material", ("材料", "材质")),
    ("spec", ("规格", "产品规格")),
    ("version", ("版次", "版本")),
    ("scale", ("比例", "SCALE")),
    ("process_route", ("工艺", "工艺路线")),
]
_TITLE_SEP_RE = re.compile(r"^\s*(.+?)\s*[:：=]\s*(.+?)\s*$")
_SCALE_RE = re.compile(r"^\s*\d+\s*[:：/]\s*\d+\s*$")     # 1:20 / 1：1 / 1/50

# 块内标题栏常把「标签」与「值」拆成两个 MTEXT（如 源氏图框：产品名称 / 餐边柜 左右相邻），
# 单串解析拿不到，需按「标签在左、值在右、同行」就近配对。
_LABEL_FIELD_MAP = [
    ("drawing_no", "产品编号"),
    ("drawing_no", "圖紙編號"),
    ("drawing_no", "图纸编号"),
    ("drawing_no", "DRAWING NUMBER"),
    ("name", "产品名称"),
    ("name", "产品名称PR.NAME"),
    ("name", "產品名稱"),
    ("name", "图纸名称"),
    ("name", "圖紙名稱"),
    ("name", "DRAWING NAME"),
    ("material", "材料"),
    ("spec", "规格"),
    ("version", "版次"),
    ("scale", "比例"),
    ("scale", "SCALE"),
]

# 配对值的字段级合法性：避免把「共 张 ;第 张」这类装饰文当比例、把「*」当材料。
def _valid_title_value(field, v):
    if not v:
        return False
    if field == "scale":
        return bool(_SCALE_RE.match(v)) or "1:" in v
    if field == "material":
        return v.strip() not in ("*", "-", "—", "无", "无材料", "")
    if field == "drawing_no":
        # 图号至少 3 字符且不能是纯符号（标题栏里「1」「-」「/」这类是页码/分隔符）
        s = v.strip()
        return len(s) >= 3 and not re.fullmatch(r"[\W_]+", s, re.UNICODE)
    return True


# 栏目标签尾部：图森/TS 类图纸的栏目标签一律带全角冒号（「产品名称：」「图号：」）。
# 旧版按 `s == lab` 精确匹配 → 这类标题栏**一个标签都命中不了**（2026-10-29 实测）。
_LABEL_TAIL_RE = re.compile(r"[\s:：;；.\-]+$")


def _norm_label(s):
    """栏目标签归一化：去尾部空白与冒号（「产品名称：」→「产品名称」）。"""
    return _LABEL_TAIL_RE.sub("", str(s or "").strip())


def _is_label_like(s, label_set):
    """这串文字像不像「栏目标签」：命中已知标签表，或以冒号结尾。
    用于竖排配对时判断「标签与值之间是否夹了别的栏目」。"""
    if not s:
        return False
    return _norm_label(s) in label_set or s.rstrip().endswith(("：", ":"))


def _pair_value_below(items, lx, ly, label_set, max_dx=300.0, max_dy=800.0):
    """取标签**正下方**最近的值（竖排标题栏）。

    判据（实测图森标题栏：产品名称： y=355335 → 二层主卧单开门 y=355162）：
      · 值在标签下方（dy>0）且不超过 max_dy，x 不向左越界、向右不超过栏宽 max_dx；
      · 标签与值之间**不夹着别的栏目标签** —— 夹住说明那个值属于下面那一栏
        （如「版本号：」与「业主确认：」之间的值不能算给版本号）。
        用「中间无标签」而不是固定像素阈值当判据，图纸整体缩放不会失灵。
    """
    best, bestd = None, None
    for (vx, vy, vs) in items:
        if _is_label_like(vs, label_set):
            continue
        dx = vx - lx
        if dx < -20.0 or dx > max_dx:
            continue
        dy = ly - vy                              # 正值 = 在标签下方
        if dy <= 0 or dy > max_dy:
            continue
        blocked = any((vy < iy < ly) and (-20.0 <= ix - lx <= max_dx)
                      and _is_label_like(is_, label_set)
                      for (ix, iy, is_) in items)
        if blocked:
            continue
        d = dy + abs(dx) * 0.3                    # 竖向距离为主，横向偏移轻微惩罚
        if bestd is None or d < bestd:
            bestd, best = d, vs
    return best


def _title_meta_from_texts(texts):
    """从图框内文字（含块内展开来的 MTEXT 标题栏）抽产品身份，补 ATTRIB 路径的空白。

    三路：
      ① 单串「键=值 / 键：值」直接解析（多数规范标题栏）；
      ② 标签/值拆成两串时，按空间就近（标签在左、值在右、y 同行 ±30）配对
         —— 本图「源氏图框」即此结构：产品名称 / 餐边柜 是相邻两串 MTEXT。
      ③ 竖排配对：标签在上、值在下（2026-10-29 新增，实测浙江图森「最新图框4.19」
         标题栏 —— 订单号：/工程名称：/产品名称： 全是「标签一栏、值下一栏」，
         旧版①②都拿不到 → 4 张门单图框的 name 全空 → 上层只能显示「第N套」）。
    """
    meta = {}
    items = []
    for t in texts:
        s = str(t.get("text") or t.get("content") or "").strip()
        p = t.get("pos")
        if not s or len(s) > 80:
            continue
        if not p or len(p) != 2:
            continue
        items.append((float(p[0]), float(p[1]), s))
    # ① 显式 键=值 / 键：值
    for (x, y, s) in items:
        m = _TITLE_SEP_RE.match(s)
        if not m:
            continue
        k, v = m.group(1).strip(), m.group(2).strip()
        if not v:
            continue
        for field, keys in _TITLE_TEXT_KEYS:
            if any(k == kk or k.endswith(kk) or k.startswith(kk) for kk in keys):
                if not meta.get(field):
                    meta[field] = v
                break
    # 中英文标题栏标签都排除（本图 源氏图框：英文标签 MODEL/PRODUCT/SIZE 紧挨在
    # 中文标签右侧，比真实值更近，不排掉就会把 MODEL 误配成图号值）。
    _label_set = {lab for _, lab in _LABEL_FIELD_MAP} | {
        "MODEL", "PRODUCT", "SIZE", "MATERIAL", "SCALE", "REVISIONS",
        "FILE NAME", "SHEET OF SHEETS", "DWN.BY", "DATE", "PRO.BY",
        "NOTE", "SHEET", "设计", "审核", "绘制", "日期", "档案编号",
        "产品结构", "修改记录", "变更人", "序号", "装订线", "技术要求",
    }
    # ② 标签 → 就近值 配对（横排：标签在左、值在右）
    # 标签比对先过 _norm_label：图森标题栏的「产品名称：」带尾部全角冒号，
    # 旧版 `s == lab` 精确匹配一个都命中不了。
    def _nlab(s):
        return re.sub(r"\s+", "", _norm_label(s)).lower()
    for field, lab in _LABEL_FIELD_MAP:
        if meta.get(field):
            continue
        _target = _nlab(lab)
        labs = [(x, y, s) for (x, y, s) in items
                if _target and (_nlab(s) == _target or _target in _nlab(s))]
        if not labs:
            continue
        lx, ly, _ = labs[0]
        best, bestd = None, None
        for (vx, vy, vs) in items:
            if vs == lab or vs in _label_set or _norm_label(vs) in _label_set:
                continue
            if _target in _nlab(vs):                # 值本身是栏目标签（含中英双语）→ 跳过
                continue
            if vx <= lx + 5:                      # 值必须在标签右侧
                continue
            if abs(vy - ly) > 6:                  # 同行容差（标题栏值基线通常与标签同排；
                                                  # 上方项目名/评审栏的值不能抢产品名）
                continue
            if (vx - lx) > 500:                   # 列宽上限，避免跨到别的栏
                continue
            if not _valid_title_value(field, vs):
                continue
            d = (vx - lx) ** 2 + (vy - ly) ** 2
            if bestd is None or d < bestd:
                bestd, best = d, vs
        if best and not meta.get(field):
            meta[field] = best
        # ③ 横排没配到 → 竖排（标签在上、值在下）
        if not meta.get(field):
            for (lx2, ly2, _s2) in labs:
                below = _pair_value_below(items, lx2, ly2, _label_set)
                if below and _valid_title_value(field, below):
                    meta[field] = below
                    break
    return meta


def title_meta_from_texts(texts):
    """公开标题栏文字→产品身份（产品尺寸/柜体展开按同一套标签配对，不再复制）。"""
    return _title_meta_from_texts(texts)


# ★ 2026-11-23（用户实报 test002「产品应该叫圆弧切角边柜，文字提取没到位」）：
#   这张图的标题栏没有「产品名称」标签，产品名是标题栏里的一条自由 TEXT
#   （实测 x≈2749/y≈230「圆弧切角边柜」）。ATTRIB/键值路径读不到，必须在
#   图面文字里补一层**产品名候选**；只认家具成品名词，板件/五金/标签一律排除。
_PRODUCT_NAME_PREFIX_RE = re.compile(
    r"^\s*(?:产品名称|产品名|名称|品名|产品)\s*[:：=]\s*", re.I)
_PRODUCT_NAME_TAIL_RE = re.compile(
    r"\s*(?:REV\.?\s*\d+|版本\s*\d+)\s*$", re.I)
_PRODUCT_NAME_SUFFIX_RE = re.compile(r"(柜|桌|床|椅|凳|几|架|台|屏风|榻)")
_PRODUCT_NAME_BAD_TOKENS = (
    "板", "组件", "拉手", "五金", "封边", "条", "脚", "孔", "槽", "钉",
    "胶", "纸", "膜", "皮", "灯", "镜", "石", "岩", "铝", "钢", "木",
    "材", "色", "号", "规格", "数量", "单位", "备注", "名称", "图号",
    "编码", "视图", "剖面", "线条", "层板", "侧板", "背板", "顶板",
    "底板", "门板", "抽屉", "柜体", "柜身", "主柜",
)


def product_name_from_texts(texts):
    """从图面自由文字里提取唯一家具产品名；无候选/多候选时返回空串。

    只做「读图上原字」，不做 AI 推断、不按图号/文件名编名字：
      · 去标签前缀（产品名称：）与尾部版本（REV.6）；
      · 必须是家具成品名词（柜/桌/床/椅/凳/几/架/台/屏风/榻）；
      · 排除板件、五金、组件、标题栏标签与视图说明；
      · 候选必须唯一，避免多产品图张冠李戴。
    """
    cands = []
    for t in texts or []:
        if not isinstance(t, dict):
            continue
        s = str(t.get("text") or t.get("content") or "").strip()
        if not s or len(s) > 40:
            continue
        s = _PRODUCT_NAME_PREFIX_RE.sub("", s)
        s = _PRODUCT_NAME_TAIL_RE.sub("", s).strip()
        if len(s) < 2 or s in ("柜体", "柜身", "主柜"):
            continue
        if any(tok in s for tok in _PRODUCT_NAME_BAD_TOKENS):
            continue
        if not _PRODUCT_NAME_SUFFIX_RE.search(s):
            continue
        if not re.search(r"[\u4e00-\u9fff]", s):
            continue
        # 纯数字/比例/尺寸串不是产品名
        if re.fullmatch(r"[\d\s.,:：/×*xX()（）\-]+", s):
            continue
        cands.append(s)

    # 同一名称可能在不同视图/明细栏重复出现；按出现次数归并，仍必须唯一。
    uniq = {}
    for s in cands:
        uniq[s] = uniq.get(s, 0) + 1
    if len(uniq) != 1:
        return ""
    name = next(iter(uniq))
    return name


# ★ 2026-11-16（亚振无锡项目图纸实测）：**无标签标题栏 → 值竖列**。
#
# 这张图的标题栏标签（名称/内容/编号/比例/面积/类别/主案…）是**块内的图形线条**，
# 文字层里根本没有标签，只有一列值自上而下排：
#     11486 「无锡景丽东苑胡总定制」   ← 名称（项目）
#     11160 「602#厨房橱柜」           ← 内容（产品）
#     10918 「01A立面」                ← 编号（图号）
#     10670 「A3-1:20」                ← 比例
#     10410 「***」 / 9629「陈观峰」 / 页码
#
# 后果（实测）：①②（键=值、标签就近）在这里全部失效 → _frame_meta 返回空 →
# 上层退回「框内文字投票」，把图面出现 6 次的材质色号 **Z-105** 投成图号，
# 14 个图框各自成产品，而参考 BOM 只有 4 个产品（A/B/C/D 面）。
#
# 定位不靠标签、靠两个强特征同处一列：图号型 token（01A立面）+ 比例型 token（A3-1:20）。
# 图号正则**强制字母段**（`01A` 的 A）：602#厨房橱柜 这类「数字+#+中文」不会被误判成图号。
_DWG_NO_COL_RE = re.compile(r"^(\d{2,3})([A-Za-z]{1,2})([^\s0-9A-Za-z]{0,6})$")
_SCALE_COL_RE = re.compile(r"^[A-Za-z]?\d*\s*[-－]?\s*\d+\s*[:：]\s*\d+\s*$")


def _title_col_values(texts, dx_tol=200.0):
    """从「无标签标题栏」的框内文字里取 项目名/内容/图号/比例。

    只返回图上原样文字，不做任何推断；取不到返回 {}。
    同一列判据：x 相邻差 ≤ dx_tol（约图框宽 1.5%）成一条竖列；
    竖列里必须同时含图号型 token 和比例型 token，否则不认。
    """
    items = []
    for t in texts or []:
        if not isinstance(t, dict):
            continue
        s = str(t.get("text") or t.get("content") or "").strip()
        p = t.get("pos")
        if not s or len(s) > 60 or not p or len(p) != 2:
            continue
        try:
            x, y = float(p[0]), float(p[1])
        except Exception:                                  # noqa: BLE001
            continue
        items.append((x, y, s))
    if len(items) < 4:
        return {}
    items.sort(key=lambda v: v[0])
    cols, cur = [], [items[0]]
    for it in items[1:]:
        if it[0] - cur[-1][0] <= dx_tol:
            cur.append(it)
        else:
            cols.append(cur)
            cur = [it]
    cols.append(cur)
    best = None
    for c in cols:
        if len(c) < 4:
            continue
        has_no = any(_DWG_NO_COL_RE.match(v[2]) for v in c)
        has_sc = any(_SCALE_COL_RE.match(v[2]) for v in c)
        if has_no and has_sc and (best is None or len(c) > len(best)):
            best = c
    if not best:
        return {}
    best.sort(key=lambda v: -v[1])                      # y 降序 = 自上而下
    out = {}
    i_no = None
    for i, v in enumerate(best):
        m = _DWG_NO_COL_RE.match(v[2])
        if m and i_no is None:
            i_no = i
            out["drawing_no"] = v[2]
            out["face"] = m.group(2).upper()            # 01A → A
            break
    if i_no is None:
        return {}
    for v in best[i_no:]:
        if _SCALE_COL_RE.match(v[2]):
            out["scale"] = v[2]
            break
    # 图号上方的文字：紧邻的一条是「内容」，再上一条是「名称」（本图框固定排版）
    above = [v[2] for v in best[:i_no]
             if not re.fullmatch(r"[\W_]+", v[2], re.UNICODE)]
    if above:
        out["content"] = above[-1]
    if len(above) >= 2:
        out["project_name"] = above[-2]
    return out


def _frame_meta(bucket):
    """从图框内的标题栏块抽产品身份（图号/名称/材料/比例/版本/工艺路线/表面处理）。

    两路来源：
      ① ATTRIB 属性块（规范图纸主路径）；
      ② 块内 MTEXT 标题栏（如本图「源氏图框」）—— 2026-10-21 新增：
         当图纸没有 ATTRIB 明细表时，标题栏信息藏在块定义文字里，必须由
         cad_dxf 展开到 texts 后在此处按「键=值」补抽，否则 图号/名称/材料 全空。
    """
    meta = {}
    for b in bucket.get("blocks") or []:
        bname = str(b.get("block_name") or "").strip()
        if not bname or bname.startswith("*"):
            continue
        attribs = b.get("attribs") or {}
        if not isinstance(attribs, dict) or not attribs:
            continue
        # 明细表行（带序号）不是标题栏，跳过
        if _is_mingxi_row(bname, attribs):
            continue
        if not _is_titleblock(bname, attribs):
            continue
        meta.update(_titleblock_meta_from(bname, attribs))
    # ② 文字兜底：把块内 MTEXT 标题栏的 键=值 补进元字段（仅填空，不覆盖 ①）
    if bucket.get("texts"):
        _txt_meta = _title_meta_from_texts(bucket.get("texts") or [])
        for _f, _v in _txt_meta.items():
            meta.setdefault(_f, _v)
    # ③ 无标签标题栏（值竖列）—— 2026-11-16，亚振无锡项目图纸实证：
    #   标签是图形线条、文字里只有一列值，①② 都拿不到 → 必须按图号+比例的强特征定位。
    #   只在「图号或名称还缺」时启用，绝不覆盖 ①② 已取到的东西。
    if bucket.get("texts") and not (meta.get("drawing_no") and meta.get("name")):
        _col = _title_col_values(bucket.get("texts") or [])
        for _f in ("drawing_no", "scale", "content", "project_name", "face"):
            if _col.get(_f) and not meta.get(_f):
                meta[_f] = _col[_f]
        # 名称按「内容 + 面」拼（两者都是图上原样事实：内容=602#厨房橱柜，面=图号里的 A）
        if not meta.get("name") and meta.get("content"):
            _face = str(meta.get("face") or "").strip()
            meta["name"] = ("%s %s面" % (meta["content"], _face)).strip() if _face \
                else str(meta["content"])
    return meta


def _frame_rows(bucket):
    """从图框内的明细表行块抽子件清单（逐 INSERT 实例成一行，不聚合）。

    ★ 2026-10-21（001 (1).dwg 实测）：**无属性块图纸的文本明细表兜底**。
      这类图纸（ZINUS 外单、中望 ZWM 格式）的图框/标题栏/明细表全是画出来的
      LWPOLYLINE + 散落 TEXT，没有 INSERT 属性块 → 旧实现 rows 恒为空 →
      14 个图框全部「0 件」，最终整份图纸解析出 0 个部件。
      兜底口径：属性块为空时，用**本框 texts** 走 extract_frame_text_bom
      （表头定位 → 定列 → 数据行按列读），产出与属性块行同构的 dict。
      韩文表头（품번/품명/규격/수량/재질/비고）已在 cad_text 的别名表中。
    """
    rows = []
    seq_rows = []
    for b in bucket.get("blocks") or []:
        bname = str(b.get("block_name") or "").strip()
        if not bname or bname.startswith("*"):
            continue
        attribs = b.get("attribs") or {}
        if not isinstance(attribs, dict) or not attribs:
            continue
        if not _is_mingxi_row(bname, attribs):
            continue
        sv = str(attribs.get("序号") or attribs.get("项次") or "").strip()
        try:
            sv_int = int(re.sub(r"\D", "", sv) or 9999)
        except Exception:
            sv_int = 9999
        seq_rows.append((sv_int, bname, attribs, b))
    seq_rows.sort(key=lambda x: x[0])
    for _, bname, attribs, b in seq_rows:
        fields = _map_attribs(attribs)
        if not any(fields.get(k) for k in _ATTR_CORE_FIELDS):
            continue
        r = _build_attr_row(bname, fields, attribs, count=1, src="mingxi")
        # 明细行的「图号」属性在 _map_attribs 里可能落到 code；这里补一个明确的 drawing_no
        for tag in ("图号", "代号", "图 号"):
            v = str(attribs.get(tag) or "").strip()
            if v:
                r["drawing_no"] = v
                break
        r.setdefault("drawing_no", "")
        rows.append(r)
    if rows:
        return rows          # 属性块路径已拿到数据，不需要文本兜底
    # —— 属性块为空 → 文本明细表兜底（2026-10-21，001 (1).dwg 实测）——
    _frame = bucket.get("frame") or {}
    _texts = bucket.get("texts") or []
    if not _texts:
        return rows
    try:
        from backend.cad_text import extract_frame_text_bom as _etb
        _trows, _ = _etb({"texts": _texts}, [_frame])
    except Exception as _e:                                  # noqa: BLE001
        print("[图框] 文本明细表兜底失败（%s）：%s" % (type(_e).__name__, str(_e)[:80]))
        return rows
    for _tr in _trows:
        _code = str(_tr.get("code") or "").strip()
        _name = str(_tr.get("name") or "").strip()
        _spec = str(_tr.get("spec") or "").strip()
        # ★ 2026-10-21：**允许「只有规格」的行**。001 (1).dwg 的单栏明细表
        #   第一列是序号（已降级为空）、名称列整列为空，身份信息全在 spec
        #   （如 `25*12.5*0.9t*2324L`）。若沿用「code 或 name 非空」的老判据，
        #   这些行会被整批过滤 → 框2/3/6/9/11/12 又归零（实测 6 个框白解析）。
        #   判据：spec / material / qty 任一非空即视为有效规格行。
        if not (_code or _name or _spec or _tr.get("material") or _tr.get("qty")):
            continue
        # ★ 2026-10-21：单栏明细表（韩文外单）的「名称」列整列为空，部件身份
        #   全在规格列（如 84*64.3*2.0T / 16*16*0.7t*470.3L）。旧代码把空 name
        #   交给 _build_attr_row，回退链 name→code→block_name 落到哨兵名
        #   "text_bom" → BOM 里出现名叫 text_bom 的假部件（实测 24/74 行中招）。
        #   改用规格作显示名（图纸事实，不编数据）；规格也没有的退化行不留假名
        #   （block_name 传空 → name 留空，交给后续 AI 补充环节补名称）。
        _disp = _name or _spec
        _row = _build_attr_row(
            "text_bom" if _disp else "",
            {"code": _code, "name": _disp, "spec": _spec,
             "material": _tr.get("material") or "", "remark": _tr.get("remark") or "",
             "material_tag": _tr.get("material_tag") or "",
             "sort_code": _tr.get("sort_code") or "",
             "qty": _tr.get("qty") or ""},
            {"序号": _tr.get("_seq_no") or _tr.get("_seq") or ""},
            count=1, src="frame_text")
        # ★ 2026-11-27：文本明细表的 code 来自图号列；没有单独 drawing_no 时
        #   直接把该 code 作为来源图号落行，避免下游「清单有图号、BOM 却空」。
        #   纯数字序号不是图号，不能回填。
        if _code and not _code.isdigit():
            _row["drawing_no"] = _code
        rows.append(_row)
    return rows


_PLACEHOLDER_NO_RE = re.compile(r"^(未编号|未命名|未识别|未知产品|产品\d+)(-\d+)?$")


def _inherit_single_product_identity(products, verbose=False):
    """全图只有 1 个「有图号 + 有名称」的产品时，让无身份图框继承它。

    场景（2026-11-19 餐边柜实测）：一份 DWG 里 58 张图框、9 张图纸，只有「总装图」
    那张的标题栏能读出 图号 K03QQ3818下 K03QQ3819上 / 名称 餐边柜；其余 8 张视图
    标题栏是空的。旧行为把它们补号成「未编号 / 未编号-2 …」并各自成根，产品树里
    「未编号」排第一、真总装图被挂成子部件，界面显示「未编号 · 总装图」。

    判定（三条全部满足才继承，多产品图不受影响）：
      · 恰好 1 个产品 既有真图号（非占位）又有名称；
      · 待继承的产品 名称与图号都为空/占位；
      · 待继承的产品 没有明细行（有料单的图不能被改身份）。

    返回继承条数（不改变调用方数据以外的任何行为）。
    """
    products = products or []
    identified = [p for p in products
                  if str(p.get("drawing_no") or "").strip()
                  and not _PLACEHOLDER_NO_RE.match(str(p.get("drawing_no")).strip())
                  and str(p.get("name") or "").strip()]
    if len(identified) != 1:
        return 0
    src = identified[0]
    n = 0
    for p in products:
        if p is src:
            continue
        if str(p.get("name") or "").strip():
            continue
        no = str(p.get("drawing_no") or "").strip()
        if no and not _PLACEHOLDER_NO_RE.match(no):
            continue
        if p.get("rows"):
            continue
        p["drawing_no"] = src.get("drawing_no")
        p["name"] = src.get("name")
        p["_identity_inherited"] = True
        n += 1
    if n and verbose:
        print("[图框身份] %d 张无标题栏图框继承唯一产品身份「%s / %s」"
              "（同一产品的多张图纸，不再补成未编号）"
              % (n, src.get("drawing_no"), src.get("name")))
    return n


def extract_multi_products(prepared, frames=None, dxf_path=None, cancel_event=None):
    """按图框切分 → 每个图框产出一个 product（标题栏身份 + 明细表子件 + 尺寸/注记）。

    返回 products 列表；无图框时返回 []（上层退化为旧的单产品逻辑，行为不变）。

    cancel_event（threading.Event）：在逐框循环里检查，用户点「取消解析」时立即中断，
    而不是把整张图（40 个图框、45~100s）解析完才在阶段边界响应。"""
    if frames is None:
        frames = detect_frames(dxf_path or prepared.get("dxf_path"))
    if not frames:
        return []
    # ★ 2026-10-29（用户口径「没有图号就命名一个图号，跟产品上的号对上」）：
    #   补图号要有基号 —— 标题栏「订单号/工程编号」那一栏的值最可靠（图纸自己印的）。
    #   图森标题栏是竖排（标签一行、值下一行），必须**带坐标配对**才取得到（纯文字投票取不到）。
    #   惰性导入 + 异常兜底：取不到基号就退到文件名编号 / GEN 前缀，绝不阻断 ②d 出产品。
    try:
        from backend.cad_drawing_no import order_no_from_items as _order_no_from_items
        from backend.cad_drawing_no import pos_items as _pos_items
    except Exception:                                         # noqa: BLE001
        _order_no_from_items = None
        _pos_items = None
    products = []
    _void_skip = 0
    for b in assign_to_frames(prepared, frames):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("用户取消了解析")
        if (b.get("frame") or {}).get("void"):
            # ★ 2026-10-29：作废框（斜线框）里的旧图框 —— 框内图元已在 ①解析层剔除，
            #   这里再明确跳过，避免读者以为「空框被漏掉」。不打任何产品。
            _void_skip += 1
            continue
        meta = _frame_meta(b)
        rows = _frame_rows(b)
        texts = [str(t.get("text") or t.get("content") or "").strip()
                 for t in (b.get("texts") or [])]
        texts = [t for t in texts if t]
        # ★ 2026-10-19：标题栏是普通 TEXT（无属性块）时 _frame_meta 拿不到图号 →
        #   框内文字投票兜底，否则产品树全按坐标命名、图号列全空（001 (1).dwg 实测）。
        _dno = str(meta.get("drawing_no") or "").strip()
        if not _dno and not (b["frame"] or {}).get("sheet_block"):
            # ★ 2026-10-29：「整张图纸块」切出的框没有标题栏，框里根本没有图号 ——
            #   文字投票只会把颜色号/型号（本图 FT-1705 是门板饰面号）误当图号，
            #   于是 6 个产品里 1 个顶着假图号、5 个补号，看着像两套编号。
            #   这类框直接跳过投票，统一走下面的「补图号」（GEN-01…06）。
            _dno = _drawing_no_from_texts(b.get("texts") or [], b["frame"])
        _ord_no = ""
        if _order_no_from_items is not None:
            try:
                _ord_no = _order_no_from_items(_pos_items(b.get("texts") or []))
            except Exception as _on_e:                        # noqa: BLE001
                # ★ 不能静默：2026-10-29 补号模块里一个 NameError 被这里吃掉，
                #   表现只是「基号只能从文件名兜底」，排查时完全看不出异常。
                _ord_no = ""
                print("[补图号] 订单号配对失败（基号退化为用户名/序号）：%s: %s"
                      % (type(_on_e).__name__, str(_on_e)[:80]))
        # ★ 2026-10-26 修正（用户实测：无锡26040271 混油门单 4 张图框 → 只出 1 个产品）：
        #   门单/柜单这类图纸**没有图号、没有明细栏，只有三视图几何**，原跳过条件
        #   （无 meta 且无 rows 且无图号）会把 4 个真实图框整批丢弃 → products=0
        #   → 上层退化成 1 个产品结构。修正：**有轮廓几何（contours 非空）即视为真实
        #   产品**——「一张图框 = 一张图纸 = 一个产品」。空图框（只有图框线、文字里
        #   也无图号、框内无任何轮廓几何）才跳过。多个无图号产品靠 build_product_tree
        #   的帧坐标兜底键 __no_no_x_y__ 各自独立成根，互不合并。
        _has_geom = bool(b.get("contours"))
        if not meta and not rows and not _dno and not _has_geom:
            continue          # 真·空图框（只有图框线、无图号、无明细栏、无几何）→ 不产出
        dims = [d.get("value") for d in (b.get("dims") or []) if d.get("value") is not None]
        # 主体视图外形 + 板厚（尺寸/用量的唯一图纸来源，明细表 ATTRIB 里没有尺寸字段）
        outline = frame_outline(b.get("contours") or [], b["frame"])
        thickness = frame_thickness(texts, dims)
        # ★ 2026-10-29：「整张图纸块」切出来的框没有标题栏属性块，产品名写在图纸顶部
        #   （如 主卧L型衣柜 / 餐边柜）—— 由 cad_sheet_frames 抽好放在 frame["title"]。
        #   标题栏 meta 有名字时以 meta 为准（规范图纸口径不变），meta 空才用它兜底。
        _title = str((b["frame"] or {}).get("title") or "").strip()
        prod = {
            "outline": outline,
            "thickness_mm": thickness,
            "drawing_no": _dno,
            "name": str(meta.get("name") or "").strip() or _title,
            # ★ 2026-11-16：标题栏「名称/内容/编号」三要素拆开留档 ——
            #   name 是给人看的产品名，project_name 是全图共用的项目名
            #   （无锡景丽东苑胡总定制），content 是产品内容（602#厨房橱柜），
            #   face 是图号里的面标识（01A → A）。产品归集按 face + content 聚合。
            "project_name": str(meta.get("project_name") or "").strip(),
            "content": str(meta.get("content") or "").strip(),
            "face": str(meta.get("face") or "").strip(),
            "material": str(meta.get("material") or "").strip(),
            "scale": str(meta.get("scale") or "").strip(),
            "version": str(meta.get("version") or "").strip(),
            "process_route": str(meta.get("process_route") or "").strip(),
            "surface_treatment": str(meta.get("surface_treatment") or "").strip(),
            "rows": rows,
            "row_count": len(rows),
            "dims": [round(float(x), 3) for x in dims],
            "texts": texts,
            "frame": b["frame"],
            "frame_block": str(b["frame"].get("name") or ""),
            # ★ 2026-10-29 标题栏「订单号/工程编号」值（竖排配对取得）—— 无图号时补号的基号
            "order_no": _ord_no,
        }
        # ★ 2026-10-29（用户口径「没明细栏就得判断这张图是不是产品总装图」）：
        #   给每张图纸打角色标（产品总装图/部件图/工艺图/节点大样图/未判定）。
        #   只加字段、不改行为 —— 是否据此裁产品由上层（②d 多产品 / 逐帧 VLM）决定。
        #   惰性导入 + 异常兜底：判定模块出问题也不能影响 ②d 出产品。
        try:
            from backend.cad_frame_role import classify as _classify_role
            _r = _classify_role(frame=b["frame"], texts=texts, row_count=len(rows),
                                drawing_no=_dno, name=prod["name"])
            prod["frame_role"] = _r["role"]
            prod["role_cn"] = _r["role_cn"]
            prod["is_product"] = _r["is_product"]
            prod["role_evidence"] = _r["evidence"]
            prod["drawing_family"] = _r.get("drawing_family")
            prod["drawing_family_cn"] = _r.get("drawing_family_cn")
            prod["drawing_domain"] = _r.get("drawing_domain")
            prod["data_route"] = _r.get("data_route")
            prod["bom_policy"] = _r.get("bom_policy")
        except Exception as _re:                                # noqa: BLE001
            print("[图框角色] 判定异常（不阻断，按旧口径当产品）：%s: %s"
                  % (type(_re).__name__, str(_re)[:80]))
            prod["frame_role"] = "unknown"
            prod["role_cn"] = "未判定"
            prod["is_product"] = True
            prod["role_evidence"] = []
        products.append(prod)
    if _void_skip:
        print("[图框] 作废框（斜线框）内 %d 张图框已跳过（不计入产品）" % _void_skip)
    # ★ 2026-10-29：无明细栏且判出「非产品」的图框（部件图/下料图/纯大样图）不再单独成产品
    #   —— 它们的内容属于同图纸里的某个总装图，由上层按就近归属挂过去。
    #   仅在「本批全部无明细栏」时启用（有明细栏的图纸按图号前缀建树，角色判据不越权）；
    #   全被判非产品时不裁（保守回退，宁可多产品，绝不丢图）。
    if products and not any(int(p.get("row_count") or 0) > 0 for p in products):
        _keep = [p for p in products if p.get("is_product")]
        if _keep and len(_keep) < len(products):
            print("[图框角色] 无明细栏图纸 %d 张 → 判定为产品 %d 张、非产品 %d 张（%s）"
                  % (len(products), len(_keep), len(products) - len(_keep),
                     "、".join("%s[%s]" % (p.get("name") or p.get("frame_block") or "?",
                                           p.get("role_cn"))
                               for p in products if not p.get("is_product"))))
            # 非产品框的信息不丢：随产品带出，供上层做就近归属与日志复核
            products = _keep + [dict(p, _not_product=True) for p in products
                                if not p.get("is_product")]
    # ★ 2026-11-19（餐边柜实测：58 张图框里只有「总装图」一张读出标题栏图号+名称，
    #   其余同名多视图（立面/剖面/节点）标题栏是空的 → 补号成「未编号 / 未编号-2 …」，
    #   产品树里「未编号」成了根、真总装图「餐边柜」反被挂成子部件，界面上就是
    #   「未编号 · 总装图」。口径：同一张图里「有图号且有名称」的产品只有 1 个时，
    #   无身份、无明细行的图框一律继承该产品身份 —— 语义等于「同一产品的多张图纸」，
    #   与 build_product_tree 的「同图号多图纸合并」一致。多产品图（门单等）每个框
    #   都有自己的名称，不满足本判据，行为不变。
    _n_inh = _inherit_single_product_identity(products, verbose=True)
    # ★ 2026-10-29（用户口径「没有图号就要命名一个图号，跟产品上的号对上」）：
    #   图框标题栏没图号 → 按「订单号/文件名编号 + 序号」补一个产品图号（TS2026010312-01…）。
    #   必须放在角色裁剪**之后**：只给真正成产品的那些框编号，序号才与图纸阅读序一一对上。
    #   顺带解决「订单号被投票成图号 → 4 个产品并成 1 个」：同一非空号被 ≥2 个无明细栏
    #   产品共用时，把它当**基号**重新编号，而不是当产品图号合并（详见 cad_drawing_no）。
    #   惰性导入 + 异常兜底：补号模块出问题也不能影响 ②d 出产品（退回 F%d / 帧坐标旧口径）。
    try:
        from backend.cad_drawing_no import mint_from_products as _mint_no
        _mint_no(products, src_path=(dxf_path or prepared.get("dxf_path")
                                     or prepared.get("src_path") or ""))
        _new = [str(p.get("drawing_no") or "") for p in products
                if p.get("drawing_no_generated")]
        if _new:
            print("[补图号] %d 个无图号产品已补号：%s"
                  % (len(_new), "、".join(_new[:8]) + ("…" if len(_new) > 8 else "")))
    except Exception as _mn_e:                                # noqa: BLE001
        print("[补图号] 异常（不阻断，产品图号留空由上层兜底）：%s: %s"
              % (type(_mn_e).__name__, str(_mn_e)[:80]))
    return products

# ── 统一图框检测口径：检查阶段 / 解析阶段共用同一套「块框 + 标题栏几何补框」 ──
def detect_frames_full(raw, doc=None, prepared=None, initial=None,
                       allow_geometric=True):
    """一次产出全量图框，供「图纸检查」和「进入解析」两条入口共用。

    旧的检查阶段只调 `detect_frames()`（块名含图框的 INSERT），解析阶段还会
    叠加「标题栏矩形补框 + 合并 + 去容器/超大」，导致同一张 J3577 检查出 3 框、
    解析出 8 框，检查阶段先渲的 3 张到解析阶段被判「框布局不同」而重画。

    本函数把解析阶段 ②d 的同一套顺序收敛成唯一实现：
      块框 detect_frames
      → 散线候选 detect_residual_frames（只报告，不并入）
      → 标题栏矩形补框 _detect_frames_by_titleblock
      → 合并 _merge_geometric_frames
      → 去容器 _drop_container_frames
      → 去超大 _drop_oversized_frames

    `initial` 允许调用方传入①解析层已经算好的块框（分区模式复用），
    `allow_geometric=False` 用于前台已勾选图框/分区时严格尊重用户选择。
    返回 {frames, residual, block_n, tb_n, merged_n, dropped_container,
          dropped_oversized}，不打印进度（由调用方按自己的进度口径记录）。

    ⛔ 2026-11-27 实测否决「体检跳过标题栏补框省 14s」的设想（勿再试）：
      BTT1174大貨圖紙 实测 skip 补框 → frames=0，不 skip → frames=19/tb_n=19，
      即该图图框**全部来自标题栏几何补框**，块框数为 0。补框不可跳。
      真正的省法在 preprocess 层做跨阶段 memo（体检算过 → 解析直接复用）。
    """
    _raw = raw or {}
    # 标题栏补框必需 prepared（texts/contours）。未由调用方传入时现场算一次——
    # 该次计算已由 cad_geometry.preprocess 的跨阶段 memo 兜住：体检先算、解析直接
    # 命中，同一份图纸全流程只做一遍几何预处理（实测 11992 实体 14s）。
    _prepared = prepared
    if initial is not None:
        frames = [dict(f) for f in (initial or [])]
    else:
        try:
            frames = list(detect_frames(_raw.get("source"), doc=doc) or [])
        except Exception:                                    # noqa: BLE001
            frames = []
    _block_n = len(frames)
    residual = []
    try:
        residual = list(detect_residual_frames(doc, frames) or [])
    except Exception:                                        # noqa: BLE001
        residual = []
    tb_n = merged_n = dropped_c = dropped_o = 0
    if allow_geometric:
        if _prepared is None:
            try:
                from backend.cad_geometry import preprocess
                _prepared = preprocess(_raw)
            except Exception:                                # noqa: BLE001
                _prepared = {}
        try:
            _tb = list(_detect_frames_by_titleblock(_prepared or {}) or [])
        except Exception:                                    # noqa: BLE001
            _tb = []
        tb_n = len(_tb)
        if _tb:
            if not frames:
                frames = _tb
                merged_n = len(frames)
            else:
                _before = len(frames)
                frames = _merge_geometric_frames(frames, _tb)
                merged_n = len(frames)
                _n_c = len(frames)
                frames = _drop_container_frames(frames)
                dropped_c = max(0, _n_c - len(frames))
                _n_o = len(frames)
                frames = _drop_oversized_frames(frames)
                dropped_o = max(0, _n_o - len(frames))
                if len(frames) > _before:
                    merged_n = len(frames)
    return {"frames": frames, "residual": residual, "block_n": _block_n,
            "tb_n": tb_n, "merged_n": merged_n,
            "dropped_container": dropped_c, "dropped_oversized": dropped_o}
