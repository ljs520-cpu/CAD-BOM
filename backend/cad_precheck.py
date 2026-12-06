# -*- coding: utf-8 -*-
"""图纸检查阶段的矢量/几何预解析缓存（2026-11-30 用户口径）。

背景
----
用户口径：① 图纸检查要把「矢量层、几何层、生成图纸」一次性做完；② AI 解析
只做语义补全，不能把同一份 CAD 再读一遍、同一批图框再渲一遍。

实现
----
`prepare(path)` 在图纸检查阶段调用 `backend.cad_parser.analyze(use_ai=False)`，
把 ① 解析层 / ② 预处理层（轮廓、图框、属性块、文本明细、尺寸链）的结果留在
进程内；`take(path)` 在 `biz_cad_recognize.cad_recognize` 入口取走并复用，
跳过 `CAD图层解析_analyze`。

键
--
主键 = 源文件绝对路径 + mtime_ns + size + frame_indices/zone_indices；
副键 = SHA1(内容) + 同样的入参。上传落盘/记录重解析时路径可能被规范化成另一个
等价路径（同内容不同绝对路径），主键会 miss；副键保证同内容仍能接上。
一次 take 不再弹出：同一份图纸重复解析/重试/取消后重跑都复用同一份结果，
只有源文件变化（mtime/size/内容）或检查阶段重新 prepare 才替换；只留最近 2 份。
"""
from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict

_LOCK = threading.Lock()
_CACHE = OrderedDict()          # path_key -> res
_DIGEST_INDEX = {}              # digest_key -> path_key
_INFLIGHT = {}                  # path_key -> threading.Event（同图并发检查单航班）
_MAX = 2


def _file_key(path, frame_indices=None, zone_indices=None):
    """源文件指纹 + 影响 analyze 结果的入参；取不到 stat 返回 None。"""
    try:
        st = os.stat(path)
    except Exception:                                    # noqa: BLE001
        return None
    fi = tuple(sorted({int(x) for x in frame_indices})) if frame_indices else None
    zi = tuple(sorted({int(x) for x in zone_indices})) if zone_indices else None
    return (os.path.abspath(str(path)), int(st.st_mtime_ns), int(st.st_size), fi, zi)


def _digest_key(path, frame_indices=None, zone_indices=None):
    """内容副键：同内容换路径/换文件名仍能命中。"""
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        fi = tuple(sorted({int(x) for x in frame_indices})) if frame_indices else None
        zi = tuple(sorted({int(x) for x in zone_indices})) if zone_indices else None
        return (h.hexdigest(), fi, zi)
    except Exception:                                    # noqa: BLE001
        return None


def _store(path_key, digest_key, res):
    _CACHE[path_key] = res
    _CACHE.move_to_end(path_key)
    if digest_key:
        _DIGEST_INDEX[digest_key] = path_key
    while len(_CACHE) > _MAX:
        old_key, _ = _CACHE.popitem(last=False)
        for dk, pk in list(_DIGEST_INDEX.items()):
            if pk == old_key:
                _DIGEST_INDEX.pop(dk, None)


def prepare(path, frame_indices=None, zone_indices=None, fast_large=False):
    """图纸检查阶段跑一次纯矢量/几何分析；失败返回 None（不阻断体检）。

    ★ 2026-12-01（A12 实测）：用户点重试/重复上传时会有两个请求同时进来，
      旧版两边都跑一遍 122MB DXF 的 analyze，CPU/内存直接翻倍。这里按
      「路径 + mtime + size」做单航班：后到者等待前序完成，然后直接读缓存。

    fast_large=True：>8MB 的图纸先试「只读 CAD + 检纸张」轻量路径；只要
      检出纸张（A12 的 6 张 Layout1），就不跑 polygonize 全量轮廓（实测单这一步
      能卡 3 分钟），直接交给出图快路。检不到纸张再回退完整 analyze。
      该结果带 _check_only，只供体检出图；解析阶段（fast_large=False）会当 miss
      重算完整 analyze，避免把「0 轮廓」的纸张清单当解析结果。"""
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext not in (".dwg", ".dxf"):
        return None
    key = _file_key(path, frame_indices, zone_indices)
    if key is None:
        return None
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            # 大图快路只给体检出图用（无 layer2/产品树）。解析阶段 fast_large=False
            # 必须当 miss 重算，否则会把 _check_only 当解析结果直接返回 → 0 部件。
            if not (hit.get("_check_only") and not fast_large):
                _CACHE.move_to_end(key)
                print("[precheck] prepare 命中内存：%s" % os.path.basename(str(path)))
                return hit
            print("[precheck] 快路结果不供解析，重算完整 analyze：%s"
                  % os.path.basename(str(path)))
        ev = _INFLIGHT.get(key)
        leader = ev is None
        if leader:
            ev = threading.Event()
            _INFLIGHT[key] = ev
    if not leader:
        # 同图已有检查在跑：等它把结果放进缓存，绝不重复 readfile/deepcopy。
        print("[precheck] 同图检查已在跑，等待复用：%s" % os.path.basename(str(path)))
        ev.wait(timeout=600)
        with _LOCK:
            hit = _CACHE.get(key)
            if hit is not None:
                _CACHE.move_to_end(key)
                print("[precheck] prepare 等待后命中：%s" % os.path.basename(str(path)))
                return hit
        print("[precheck] 前序检查未产出结果，跳过重复计算：%s" % os.path.basename(str(path)))
        return None

    try:
        dk = _digest_key(path, frame_indices, zone_indices)
        res = None
        doc = None
        fast_paper = False
        if fast_large:
            try:
                from backend import cad_frames as _cf
                _raw = _cf.read_cad(str(path), keep_dxf=True, return_doc=True,
                                    zone_indices=zone_indices or None)
                _doc = _raw.pop("_doc", None)
                try:
                    from backend import cad_paper_frames as _cpf
                    _sheets = _cpf.detect_paper_sheets(_doc, ["[precheck] 大图快路"]) or []
                except Exception as _se:                     # noqa: BLE001
                    _sheets = []
                    print("[precheck] 大图纸张检测失败（%s: %s）→ 完整 analyze"
                          % (type(_se).__name__, str(_se)[:80]))
                if _sheets:
                    _tb = {}
                    try:
                        from backend.cad_text import extract_titleblock as _ext_tb
                        _tb = _ext_tb(_raw) or {}
                    except Exception as _e_tb:               # noqa: BLE001
                        print("[precheck] 大图标题栏快读跳过（%s）" % type(_e_tb).__name__)
                    res = {
                        "raw": _raw,
                        "frames": [], "view_frames": [],
                        "layer2": {"contour_count": 0, "closed_count": 0},
                        "paper_sheets": _sheets,
                        "titleblock_meta": _tb,
                        "fast_paper": True,
                        "paper_sheet_count": len(_sheets),
                        "_check_only": True,
                    }
                    doc, fast_paper = _doc, True
                    print("[precheck] 大图快路：%s（%d 张纸张，跳过全量轮廓）"
                          % (os.path.basename(str(path)), len(_sheets)))
                elif _doc is not None:
                    print("[precheck] 大图快路未检出纸张（%s）→ 完整 analyze"
                          % os.path.basename(str(path)))
                    try:
                        _doc.close()
                    except Exception:                        # noqa: BLE001
                        pass
            except Exception as _fe:                         # noqa: BLE001
                print("[precheck] 大图快路失败（%s）→ 完整 analyze" % str(_fe)[:80])
        if res is None:
            try:
                from backend import cad_parser as _cp
                res = _cp.analyze(str(path), use_ai=False,
                                  frame_indices=frame_indices or None,
                                  zone_indices=zone_indices or None,
                                  keep_render_doc=True)
            except Exception as e:                           # noqa: BLE001
                print("[图纸检查] 矢量/几何预解析跳过（%s: %s）"
                      % (type(e).__name__, str(e)[:120]))
                return None
            if not isinstance(res, dict):
                return None
            doc = res.pop("_doc", None)
            # ★ 2026-11-30：缓存的是整份解析层结果，标题栏必须在这里补齐一次。
            #   旧缓存/子集 analyze 可能只回了 raw/layer2 而 titleblock_meta 为空，
            #   下游会因此合成不了产品根（BTT1174 规格丢失）。按 raw.texts 重算，成本毫秒级。
            try:
                if not (res.get("titleblock_meta") or {}).get("drawing_no"):
                    from backend.cad_text import extract_titleblock as _ext_tb
                    _tb = _ext_tb(res.get("raw") or {})
                    if _tb:
                        res["titleblock_meta"] = _tb
                        print("[precheck] 标题栏按原始文字补齐：%s / %s / %s"
                              % (_tb.get("drawing_no") or "空", _tb.get("name") or "空",
                                 _tb.get("spec") or "空"))
            except Exception as _e_tb:                       # noqa: BLE001
                print("[precheck] 标题栏补齐跳过（%s）" % str(_e_tb)[:80])
        # 检查阶段把同一份 doc 交给出图，避免 _prepare 再 readfile 一次。
        # 纸张快路的 doc 必须进缓存：下一次检查出图要用，否则又 readfile 122MB；
        # 普通解析的 doc 只活到本次调用结束，不长期持有。
        raw = res.get("raw") if isinstance(res.get("raw"), dict) else None
        if raw is not None:
            raw.pop("_doc", None)
        cache_res = res
        if fast_paper and doc is not None:
            cache_res = dict(res)
            cache_res["_doc"] = doc
        with _LOCK:
            _store(key, dk, cache_res)
        print("[precheck] prepare 新算并缓存：%s（%d 框 / %d 轮廓）"
              % (os.path.basename(str(path)), len(res.get("frames") or res.get("view_frames") or []),
                 int((res.get("layer2") or {}).get("contour_count") or 0)))
        if doc is not None:
            _call_res = dict(res)
            _call_res["_doc"] = doc
            return _call_res
        return res
    finally:
        with _LOCK:
            _INFLIGHT.pop(key, None)
        ev.set()


def take(path, frame_indices=None, zone_indices=None):
    """解析阶段读取预解析结果；没有/文件变了返回 None。

    只读不弹出：②解析重试/取消后重跑、或检查后重复点解析，都不再重读 CAD。
    """
    key = _file_key(path, frame_indices, zone_indices)
    if key is None:
        return None
    with _LOCK:
        res = _CACHE.get(key)
        if res is not None:
            _CACHE.move_to_end(key)
            if res.get("fast_paper"):
                print("[precheck] take 跳过体检大图快路（无全量轮廓，解析需完整 analyze）：%s"
                      % os.path.basename(str(path)))
                return None
            print("[precheck] take 命中路径键：%s" % os.path.basename(str(path)))
            return res
    # 路径键 miss → 用内容副键（同内容被规范化/复制成另一个路径时）
    dk = _digest_key(path, frame_indices, zone_indices)
    if not dk:
        return None
    with _LOCK:
        pk = _DIGEST_INDEX.get(dk)
        res = _CACHE.get(pk) if pk else None
    if res is not None:
        if res.get("fast_paper"):
            print("[precheck] take 跳过体检大图快路（内容副键）：%s"
                  % os.path.basename(str(path)))
            return None
        print("[precheck] take 命中内容副键：%s" % os.path.basename(str(path)))
    return res


def drop(path):
    """同名文件重传：立即失效该路径的旧预解析，避免检查/解析吃到上一版结果。"""
    p = os.path.abspath(str(path or ""))
    if not p:
        return
    with _LOCK:
        for key in list(_CACHE.keys()):
            if key[0] != p:
                continue
            _CACHE.pop(key, None)
            for dk, pk in list(_DIGEST_INDEX.items()):
                if pk == key:
                    _DIGEST_INDEX.pop(dk, None)


def clear():
    """测试/切换用：清空进程内预解析缓存。"""
    with _LOCK:
        _CACHE.clear()
        _DIGEST_INDEX.clear()

