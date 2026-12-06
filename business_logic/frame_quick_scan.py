# -*- coding: utf-8 -*-
"""图框快扫 —— 不 readfile，只扫原始 DXF 组码，秒级列出图纸里的所有图框。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
为什么需要它（2026-10-14 实测，A项目图纸.dwg → 24.7MB DXF）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
旧路径 list_frame_candidates / detect_frames 为了拿几十个图框的坐标，
要把整份 DXF 用 ezdxf.readfile 全解析：

    端到端 cad 解析 45.75s，其中 readfile 独占 32s（冷启动）
    ├─ LibreDWG DWG→DXF     1.96s   4.3%
    ├─ ezdxf readfile      31.95s  70.0%   ← 为拿图框付的冤枉钱
    ├─ 轮廓成环             5.14s  11.2%
    ├─ 标注绑定             4.13s   9.0%
    └─ detect_frames        0.67s   1.5%   ← 图框本身只占 1.5%

事实：**图框识别本身不慢，慢在它搭了整条全解析链路的车**。
而「列出图框让用户在界面勾选」这个交互，根本不需要行}+(...)$-example of full parse.

本模块只从 DXF 文本里取两样东西：
    ① ENTITIES 段每个 INSERT 的 块名(2) / 插入点(10,20) / 缩放(41,42) / 旋转(50)
    ② BLOCKS   段每个块定义内含实体的坐标点 → 该块的**局部包围盒**（每个块定义只算一次）
再对命中的图框块做一次仿射变换，得到每张图框的真实包围盒。

实测：0.40s vs 6.04s（15×），46 框集合与 ezdxf 完全一致，坐标最大误差 0.53mm。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
技术栈：纯标准库（re/os/json/math）+ 可选 ezdxf（仅用于自检比对）
       零 API、零大模型、零 token
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
用法：
    from business_logic import frame_quick_scan as FQ
    frames = FQ.frames("xx.dwg")            # 自动 DWG→DXF + 磁盘缓存
    frames = FQ.frames("xx.dxf", cache=False)
    FQ.prewarm("xx.dwg")                    # 上传后后台预热 DWG→DXF（点图框按钮不等转换）

命令行（自检 / 与 ezdxf 对齐比对）：
    python business_logic/frame_quick_scan.py 图纸.dwg
    python business_logic/frame_quick_scan.py 图纸.dwg --cmp      # 与 ezdxf detect_frames 逐框比对
    python business_logic/frame_quick_scan.py 图纸.dwg --bench    # 多轮计时（冷 / 热）
"""
import os
import re
import io
import math
import time
import copy
import threading
import hashlib
import collections

# 2026-10-16：本文件从项目根迁入 business_logic/。.cache/ 与 LibreDWG 便携版都在**项目根**。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

__all__ = ["frames", "scan", "scan_frames", "frames_from_scan", "detailed", "zones",
           "resolve_dxf", "prewarm", "FRAME_NAME_RE", "MIN_W", "MIN_H"]

# ── 图框判定规则 ──────────────────────────────────────────────────────
# ★ 口径必须与 backend/cad_parser.py **完全一致**，否则两边图框数对不上（下标 = 前台勾选，
#   任何一侧多/少都会让用户勾错图纸）。所以这里**优先动态继承项目里的定义**，
#   只有在项目模块不可用时（独立分发）才退回下面的副本。
_DEFAULT_NAME_RE = re.compile(r"(A\d\^_\^分区图框|坚朗图框|ZN图框|图框|源氏图框)", re.I)
MIN_W, MIN_H = 40.0, 25.0                    # 绝对尺寸下限（挡灰尘块）
_ASPECT_LO, _ASPECT_HI = 0.4, 2.5            # 长宽比窗口（挡会签栏/条状表格）

FRAME_NAME_RE = _DEFAULT_NAME_RE
_RULES_DONE = False


def _rules():
    """一次性接管项目里的图框口径（成功后 FRAME_NAME_RE 就是项目那个）。"""
    global FRAME_NAME_RE, MIN_W, MIN_H, _RULES_DONE, _ASPECT_LO, _ASPECT_HI
    if _RULES_DONE:
        return FRAME_NAME_RE, MIN_W, MIN_H
    try:
        import sys
        _d = _ROOT
        if _d not in sys.path:
            sys.path.insert(0, _d)
        from backend import cad_parser as CL                                  # noqa: WPS433
        FRAME_NAME_RE = getattr(CL, "_FRAME_NAME_RE", FRAME_NAME_RE)
        MIN_W = float(getattr(CL, "_FRAME_MIN_W", MIN_W))
        MIN_H = float(getattr(CL, "_FRAME_MIN_H", MIN_H))
        _ASPECT_LO = float(getattr(CL, "_FRAME_ASPECT_LO", _ASPECT_LO))
        _ASPECT_HI = float(getattr(CL, "_FRAME_ASPECT_HI", _ASPECT_HI))
        global ZONE_MIN_TEXT_H, ZONE_FILL_RATIO, ZONE_MAX_N
        ZONE_MIN_TEXT_H = float(getattr(CL, "_ZONE_MIN_TEXT_H", ZONE_MIN_TEXT_H))
        ZONE_FILL_RATIO = float(getattr(CL, "_ZONE_FILL_RATIO", ZONE_FILL_RATIO))
        ZONE_MAX_N = int(getattr(CL, "_ZONE_MAX_N", ZONE_MAX_N))
    except Exception:                                             # noqa: BLE001
        pass                       # 项目模块不可用（被占用/语法异常）→ 用内置副本
    _RULES_DONE = True
    return FRAME_NAME_RE, MIN_W, MIN_H

_COORD_CODES = ("10", "20", "11", "21")

# 图线类实体（只有这些的坐标算「块的真实轮廓」；TEXT/ATTRIB/INSERT 的点是定位点，
# 离图线可能很远 —— 实测 sdada 块把文字定位点算进去，包围盒虚高近一倍）
_GEO_TYPES = {"LINE", "LWPOLYLINE", "POLYLINE", "VERTEX", "ARC", "CIRCLE",
              "SOLID", "TRACE", "3DFACE", "SPLINE", "ELLIPSE"}

# 大分区（detect_zones 同口径）+_ZONE_MAX_N 等会由 _rules() 从项目继承
ZONE_MIN_TEXT_H = 150.0
ZONE_FILL_RATIO = 0.95
ZONE_MAX_N = 8
# 图框快扫磁盘缓存目录：读配置（common/app_config.py → storage.cache_dir，默认 .cache）。
# 此前写死 <项目根>/.cache/图框快扫，换盘/换机要改代码。
try:
    from common.app_config import cache_dir as _cfg_cache_dir
    _CACHE_DIR = os.path.join(_cfg_cache_dir(), "图框快扫")
except Exception:                                            # noqa: BLE001 —— 配置异常回落原布局
    _CACHE_DIR = os.path.join(_ROOT, ".cache", "图框快扫")

# ──────────────────────────────────────────────────────────────────────
# ②½ 进程内扫描缓存（2026-10-18）
# ──────────────────────────────────────────────────────────────────────
# 为什么加：磁盘 JSON 缓存只覆盖 frames()/zones() 的**最终结果**，而 detailed()
# 每次调用仍要重扫两遍全文（A项目图纸 - V2：scan 0.38s + 分区扫描 0.27s ≈ 0.65s），
# 前台每点一次「检测图框」/ 勾一次分区都全额重付 —— 磁盘缓存形同虚设。
# 现在：扫描原始产物（inserts/块包围盒/分区矩形/大文字）按
#     (绝对路径, 大小, mtime, 文字高度) 进内存缓存，文件一改 key 自动失效；
#     detailed() 再叠一层**结果级**缓存，重复点击毫秒级返回。
# 线程安全：web 服务多请求并发 → 字典读写加锁；扫描本身纯 CPU 无副作用，
#     并发重复扫同一文件只是多耗一次 CPU，结果一致，不做去重合并。
_SCAN_MEM = {}                 # key -> (inserts, local, rects, big_texts)
_SCAN_MEM_MAX = 8              # 同时缓存几份图纸的扫描产物（FIFO 淘汰）
_SCAN_MEM_LOCK = threading.Lock()
_SCAN_INFLIGHT = {}            # key -> Event —— 单航班：防并发重复扫同一文件
_DET_MEM = {}                  # key -> detailed() 完整结果（深拷贝隔离）
_DET_MEM_MAX = 8
_DET_MEM_LOCK = threading.Lock()


def _scan_mem_key(path, min_text_h):
    st = os.stat(path)
    return (os.path.abspath(path), st.st_size, int(st.st_mtime), float(min_text_h))


def _mem_put(store, lock, key, val, cap):
    with lock:
        if len(store) >= cap:
            try:                                   # dict 保序 → 弹最早入库的
                store.pop(next(iter(store)))
            except StopIteration:                  # pragma: no cover
                pass
        store[key] = val


def _scan_all_cached(path, min_text_h=None):
    """_scan_all 的内存缓存版：命中零成本，未命中才真扫并入库。

    单航班（2026-10-18）：前台连点两下「检测图框」/ 前端 change+click 连发时，
    多个请求会同时穿透缓存各扫一遍全文 —— 4 线程实测各自 1.5s（GIL 争抢，
    比串行还慢）。现在同一 key 只有领头线程真扫，其余线程等 Event 醒来直接
    读缓存；领头线程扫失败（IO 异常）会放行等待者自己去试，不会互相锁死。
    """
    if min_text_h is None:
        min_text_h = ZONE_MIN_TEXT_H
    try:
        key = _scan_mem_key(path, min_text_h)
    except Exception:                                         # noqa: BLE001
        return _scan_all(path, min_text_h)
    while True:
        with _SCAN_MEM_LOCK:
            hit = _SCAN_MEM.get(key)
            if hit is not None:
                return hit + (0.0,)                # 命中：elapsed 记 0（调用方本就忽略）
            ev = _SCAN_INFLIGHT.get(key)
            if ev is None:
                ev = threading.Event()
                _SCAN_INFLIGHT[key] = ev
                leader = True
            else:
                leader = False
        if leader:
            break
        ev.wait(timeout=600)                       # 等领头线程扫完 → 回循环查缓存
    try:
        res = _scan_all(path, min_text_h)
    except Exception:
        with _SCAN_MEM_LOCK:
            _SCAN_INFLIGHT.pop(key, None)
        ev.set()                                   # 放行等待者：缓存仍空 → 它们去试
        raise
    _mem_put(_SCAN_MEM, _SCAN_MEM_LOCK, key, res[:4], _SCAN_MEM_MAX)
    with _SCAN_MEM_LOCK:
        _SCAN_INFLIGHT.pop(key, None)
    ev.set()
    return res


# ──────────────────────────────────────────────────────────────────────
# ① 轻量 DWG→DXF（只依赖项目自带的 LibreDWG 便携版；失败就返回 None）
# ──────────────────────────────────────────────────────────────────────
def _libredwg():
    for base in (_ROOT, os.path.join(_ROOT, "bin")):
        for nm in ("dwg2dxf.exe", "dwg2dxf"):
            p = os.path.join(base, "libredwg-0.14.8599-win64", nm)
            if os.path.exists(p):
                return p
            p = os.path.join(base, nm)
            if os.path.exists(p):
                return p
    return ""


def _dxf_fresh(cand, src):
    """转换副本是否可复用：非空 + 不比 DWG 旧（mtime 口径，与 frames 磁盘缓存一致）。"""
    try:
        return (os.path.getsize(cand) > 1024
                and os.path.getmtime(cand) >= os.path.getmtime(src))
    except Exception:                                         # noqa: BLE001
        return False


def _dxf_cache_path(src):
    """DWG → .cache/图框快扫/dxf_<hash>.dxf（key = 绝对路径+大小+mtime）。

    为什么不长期依赖同级 *_lrdwg.dxf：cad_parser 解析完成后会删掉它
    （避免同目录残留几十 MB），导致每点一次「检测图框」都要重转 ≈3.2s。
    放 .cache 里的自持副本不受那个清理影响，图框按钮随点随有。
    """
    st = os.stat(src)
    raw = "%s|%d|%d" % (os.path.abspath(src), st.st_size, int(st.st_mtime))
    return os.path.join(_CACHE_DIR,
                        "dxf_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20] + ".dxf")


_DXF_CACHE_MAX_N = 4                       # 最多留几份转换副本
_DXF_CACHE_MAX_BYTES = 400 * 1024 * 1024   # 副本总体积上限 400MB
_DXF_INFLIGHT = {}                         # src -> Event（转换单航班）
_DXF_LOCK = threading.Lock()


def _dxf_cache_gc():
    """转换副本总量控制：超个数/体积上限就删最旧的（mtime 最早）。"""
    try:
        names = [f for f in os.listdir(_CACHE_DIR)
                 if f.startswith("dxf_") and f.endswith(".dxf")]
    except Exception:                                         # noqa: BLE001
        return
    if not names:
        return
    items = []
    for f in names:
        p = os.path.join(_CACHE_DIR, f)
        try:
            items.append((os.path.getmtime(p), os.path.getsize(p), p))
        except Exception:                                     # noqa: BLE001
            continue
    items.sort()
    total = sum(s for _m, s, _p in items)
    while items and (len(items) > _DXF_CACHE_MAX_N or total > _DXF_CACHE_MAX_BYTES):
        _m, s, p = items.pop(0)
        total -= s
        try:
            os.remove(p)
        except (OSError, SystemExit):                        # noqa: BLE001
            # SystemExit: WorkBuddy 沙箱安全删除守卫拦截 os.remove
            pass


def _convert_dxf(src, target):
    """LibreDWG 转换（单航班）：同源文件并发调用只转一次。

    没有这层保护时，「上传预热线程」和「用户同时点检测图框」会各起一个
    LibreDWG 写同一个输出文件，可能写坏；现在后到者等前一个人转完直接捡。
    """
    key = os.path.abspath(src)
    with _DXF_LOCK:
        ev = _DXF_INFLIGHT.get(key)
        if ev is None:
            ev = threading.Event()
            _DXF_INFLIGHT[key] = ev
            leader = True
        else:
            leader = False
    if not leader:
        ev.wait(timeout=600)
        return _dxf_fresh(target, src)
    try:
        exe = _libredwg()
        if not exe:
            return False
        import subprocess
        try:
            subprocess.run([exe, "-y", "-o", target, src],
                           capture_output=True, timeout=600)
        except Exception:                                     # noqa: BLE001
            return False
        return _dxf_fresh(target, src)
    finally:
        with _DXF_LOCK:
            _DXF_INFLIGHT.pop(key, None)
        ev.set()


def resolve_dxf(src, cache=True):
    """.dxf 直接返回；.dwg 按三级找转换副本，都没有才现场转换：

    ① 同级 *_lrdwg.dxf（cad_parser 解析链刚转的，活着就白捡）
    ② .cache/图框快扫/dxf_<hash>.dxf（本模块自持副本，不怕解析完成后的清理）
    ③ 现场转换 —— 结果落 ② 的路径（cache=True），转换带单航班、总量有 GC

    cache=False = 强制重新转换到同级路径（旧语义，自检/调试用）。
    """
    if not src or not os.path.exists(src):
        return ""
    low = src.lower()
    if low.endswith(".dxf"):
        return src
    if not low.endswith(".dwg"):
        return ""
    out = os.path.splitext(src)[0] + "_lrdwg.dxf"          # ① 同级副本
    if cache and _dxf_fresh(out, src):
        return out
    ccp = ""                                                # ② .cache 自持副本
    if cache:
        try:
            ccp = _dxf_cache_path(src)
            if _dxf_fresh(ccp, src):
                return ccp
        except Exception:                                   # noqa: BLE001
            ccp = ""
    target = ccp or out                                     # ③ 现场转换
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
    except Exception:                                       # noqa: BLE001
        pass
    if not _convert_dxf(src, target):
        return ""
    if cache:
        _dxf_cache_gc()
    return target


def prewarm(src):
    """后台预热：上传 .dwg 后先把 DWG→DXF 转了，再顺手把 detailed() 也跑掉。

    两件事都为「刚上传就点检测图框」这一次点击服务：
    ① LibreDWG 转换 4.8MB DWG 实测 ≈3.2s —— 不预热首击必超 1s；
    ② detailed() 本身要扫一遍全文（≈0.7s）—— 用户上传后总要填一会表单
       （选分区/看设置），这点时间足够后台扫完，首击直接命中结果缓存。

    纯优化：失败静默、单航班去重（转换和扫描各自去重）、结果落 .cache/内存缓存。
    用户手快在上热完成前就点了 → 单航班让点击线程当领头，本线程转为等待，
    不会出现两份重复扫描。
    """
    try:
        if resolve_dxf(src):
            detailed(src, cache=True)
    except Exception:                                       # noqa: BLE001
        pass


# ──────────────────────────────────────────────────────────────────────
# ② 流式组码扫描
# ──────────────────────────────────────────────────────────────────────
def _f(v):
    try:
        return float(v)
    except Exception:
        return None


def scan(path):
    """扫一遍 DXF → (inserts, block_local_bbox, elapsed)

    inserts         : [{blk,x,y,sx,sy,rot,attribs}]  ENTITIES 段所有 INSERT
    block_local_bbox: {块名: [xmin,ymin,xmax,ymax]}  块定义局部包围盒

    2026-10-18：改为 _scan_all 的薄封装 —— 一遍流式扫描同时产出 INSERT /
    块包围盒 / 分区矩形 / 大文字（旧实现读两遍全文），并按 (路径,大小,mtime)
    走进程内缓存，重复调用毫秒级。缓存对象只读，调用方不得改写返回值。
    """
    inserts, local, _rects, _big_texts, elapsed = _scan_all_cached(path)
    return inserts, local, elapsed


def _affine_bbox(bb, x, y, sx, sy, rot):
    """块定义的局部框 (x0,y0,x1,y1) → 插入到模型空间后的包围盒。

    缩放 / 旋转 / 平移一次算完；四角都变换再取并集（旋转 45° 时不能只缩放）。
    """
    x0, y0, x1, y1 = bb
    a = math.radians(rot or 0.0)
    ca, sa = math.cos(a), math.sin(a)
    xs, ys = [], []
    for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        px *= sx
        py *= sy
        xs.append(x + px * ca - py * sa)
        ys.append(y + px * sa + py * ca)
    return min(xs), min(ys), max(xs), max(ys)


def _ins_bbox(ins, local):
    """INSERT 在模型空间的包围盒（块定义局部框 × 缩放 + 旋转 + 插入点）。

    返回 (x0, y0, x1, y1)；块定义缺包围盒/是退化块 → None。
    """
    bb = local.get(ins["blk"])
    if bb is None or bb[0] == 1e30:
        return None
    return _affine_bbox(bb, ins["x"], ins["y"],
                        ins["sx"], ins["sy"], ins.get("rot") or 0.0)


def _block_children(path):
    """BLOCKS 段里「每个块定义 INSERT 了哪些子块」+ 纯几何包围盒。

    返回 (children, geo)：
      children —— {块名: [(子块, x, y, sx, sy, rot)]}
      geo      —— {块名: [x0, y0, x1, y1]}，只统计**图线类**实体的坐标
                  （LINE/LWPOLYLINE/ARC/CIRCLE/SPLINE…），不含 TEXT/ATTRIB/INSERT
                  的插入点 —— 文字定位点常常离图线很远，混进来包围盒会虚胖。

    为什么需要（2026-10-29 实测）：图纸块常常只是**一层套壳** ——
    `WPDZ-2022-12.28整装图纸订单.dwg` 的 `sdada` 块里只有一个嵌套 INSERT，
    真正的图线全在子块里。`_scan_all` 只把嵌套 INSERT 的**插入点**当坐标点，
    算出的块包围盒 6127×10736，真实是 15168×14400（宽差 2.5 倍）→
    图框列表的框比解析链窄一大截，产品名也全落在框外取不到。
    本函数只给「整张图纸块」兜底路径补这一层（不改变既有图框块的取值口径）。
    """
    out, geo = {}, {}
    try:
        with io.open(path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.read().split("\n")
    except Exception:                                        # noqa: BLE001
        return out, geo
    if len(lines) % 2:
        lines.append("")
    section, sec_hdr = None, False
    cur_block, cur_block_hdr = None, False
    cur = None                                  # 块定义里的一个嵌套 INSERT
    cur_type = ""                               # 块定义里当前实体的类型

    def flush():
        nonlocal cur
        if cur is not None and cur["blk"] and cur_block:
            out.setdefault(cur_block, []).append(cur)
        cur = None

    _it = iter(lines)
    for code, val in zip(_it, _it):
        code = code.strip()
        if code == "0":
            et = val
            flush()
            cur_type = ""
            if et == "SECTION":
                section, sec_hdr = None, True
            elif et == "ENDSEC":
                section, cur_block, cur_block_hdr = None, None, False
            elif et == "BLOCK":
                cur_block, cur_block_hdr = None, True
            elif et == "ENDBLK":
                cur_block, cur_block_hdr = None, False
            elif section == "BLOCKS":
                cur_type = et
                if et == "INSERT":
                    cur = {"blk": "", "x": 0.0, "y": 0.0,
                           "sx": 1.0, "sy": 1.0, "rot": 0.0}
            continue
        if sec_hdr:
            if code == "2":
                section = val
                sec_hdr = False
            continue
        if section != "BLOCKS":
            continue
        if code == "2":
            if cur_block_hdr:
                cur_block = val
                cur_block_hdr = False
                out.setdefault(cur_block, [])
            elif cur is not None and not cur["blk"]:
                cur["blk"] = val
            continue
        if cur is not None:
            if code == "10":
                cur["x"] = _f(val) or 0.0
            elif code == "20":
                cur["y"] = _f(val) or 0.0
            elif code == "41":
                cur["sx"] = _f(val) or 1.0
            elif code == "42":
                cur["sy"] = _f(val) or 1.0
            elif code == "50":
                cur["rot"] = _f(val) or 0.0
            continue
        if cur_type in _GEO_TYPES and cur_block and code in _COORD_CODES:
            v = _f(val)
            if v is not None:
                bb = geo.setdefault(cur_block, [1e30, 1e30, -1e30, -1e30])
                if code in ("10", "11"):
                    if v < bb[0]:
                        bb[0] = v
                    if v > bb[2]:
                        bb[2] = v
                else:
                    if v < bb[1]:
                        bb[1] = v
                    if v > bb[3]:
                        bb[3] = v
    flush()
    return out, geo


def _resolve_block_bbox(local, children, name, cache=None, stack=None, geo=None):
    """块定义的**真实**包围盒：几何图线 ∪ 所有嵌套 INSERT 展开后的范围（递归）。

    基框优先用 `geo`（纯图线，不含文字/插入点的定位点），没有图线才退回
    `local`（_scan_all 的全坐标框）。循环引用（A 嵌 B、B 又嵌 A）用 stack 拦下。
    """
    if cache is None:
        cache = {}
    if name in cache:
        return cache[name]
    stack = stack or set()
    # 基框：优先纯图线框；块里没有图线但有子块（纯套壳，如 sdada）→ 只信子块，
    # 不能退回全坐标框 —— 那里面唯一的「坐标」正是子块插入点，会把框拉偏。
    bb = (geo or {}).get(name)
    if bb is None or bb[0] == 1e30:
        bb = None if children.get(name) else local.get(name)
    base = None
    if bb is not None and bb[0] != 1e30:
        base = (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3]))
    if name in stack:
        # 循环引用：不再往下钻，用全坐标框兜底（缓存里一般已有几何图线框）
        fb = local.get(name)
        if fb is None or fb[0] == 1e30:
            return base
        return (float(fb[0]), float(fb[1]), float(fb[2]), float(fb[3]))
    for ch in children.get(name) or ():
        cb = _resolve_block_bbox(local, children, ch["blk"], cache, stack | {name}, geo)
        if cb is None:
            continue
        cbox = _affine_bbox(cb, ch["x"], ch["y"], ch["sx"], ch["sy"], ch["rot"])
        if base is None:
            base = cbox
        else:
            base = (min(base[0], cbox[0]), min(base[1], cbox[1]),
                    max(base[2], cbox[2]), max(base[3], cbox[3]))
    if base is None:
        return None
    cache[name] = base
    return base


def _sheet_frames_from_scan(inserts, local, dxf=None):
    """无图框块 → 「整张图纸块」兜底（2026-10-29，与 detect_frames 同源同口径）。

    图纸块 = 同名重复的大 INSERT（见 backend/cad_sheet_frames）。这里只把流式扫描
    的 INSERT 摊成它的输入；产品名在这一层拿不到（快扫不收普通文字），
    由 detailed() 补（见 _fill_sheet_titles）。

    dxf= —— 给了就把块定义的包围盒换成「展开嵌套块后的真实包围盒」
    （图纸块常是一层套壳，直接用直接坐标会把框算窄，见 _block_children）。
    """
    try:
        import sys
        if _ROOT not in sys.path:
            sys.path.insert(0, _ROOT)
        from backend import cad_sheet_frames as _SF                  # noqa: WPS433
    except Exception:                                               # noqa: BLE001
        return []
    try:
        if not _SF.enabled():
            return []
    except Exception:                                               # noqa: BLE001
        return []
    if dxf:
        try:
            _ch, _geo = _block_children(dxf)
            if _ch or _geo:
                _lc, _cache = dict(local or {}), {}
                for _nm in {i.get("blk") for i in inserts}:
                    _rb = _resolve_block_bbox(_lc, _ch, _nm, _cache, geo=_geo)
                    if _rb is not None:
                        _lc[_nm] = list(_rb)
                local = _lc
        except Exception:                                           # noqa: BLE001
            pass
    items = []
    for ins in inserts:
        nm = ins.get("blk") or ""
        if not nm or nm.startswith("*") or (ins.get("attribs") or {}):
            continue
        bb = _ins_bbox(ins, local)
        if not bb:
            continue
        items.append({"name": nm, "x0": bb[0], "y0": bb[1], "x1": bb[2], "y1": bb[3],
                      "pos": [ins.get("x") or 0.0, ins.get("y") or 0.0]})
    try:
        return _SF.detect_sheet_frames(items)
    except Exception:                                               # noqa: BLE001
        return []


def frames_from_scan(inserts, local, name_re=FRAME_NAME_RE,
                     min_w=MIN_W, min_h=MIN_H, aspect=True, dxf=None):
    """仿射变换 + 尺寸/长宽比过滤 → 与 detect_frames 同结构的 frames 列表。

    ★ 2026-10-29：一个图框块都没有时，退「整张图纸块」（无图框块图纸的兜底）。
      与解析链 detect_frames 用同一个模块算，框数/顺序/包围盒才和 ②d 出产品对得上
      （前台勾选的是下标）。

    dxf= —— 整张图纸块兜底时用来展开嵌套块、修正包围盒（见 _block_children）。
    """
    out = []
    for ins in inserts:
        nm = ins["blk"]
        if not nm or not name_re.search(nm):
            continue
        bb = _ins_bbox(ins, local)
        if not bb:
            continue
        fx0, fy0, fx1, fy1 = bb
        w, h = fx1 - fx0, fy1 - fy0
        if w < min_w or h < min_h:
            continue
        if aspect:
            lo, hi = (w, h) if w <= h else (h, w)
            ar = hi / lo if lo > 0 else 0.0
            if not (_ASPECT_LO <= ar <= _ASPECT_HI):
                continue
        out.append({"name": nm, "x0": fx0, "y0": fy0, "x1": fx1, "y1": fy1,
                    "pos": [ins["x"], ins["y"]]})
    if not out:
        out = _sheet_frames_from_scan(inserts, local, dxf=dxf)
    out.sort(key=lambda f: (f["x0"], f["y0"]))
    return out


# ──────────────────────────────────────────────────────────────────────
# ③ 对外主入口（带磁盘结果缓存，二次调用毫秒级）
# ──────────────────────────────────────────────────────────────────────
def _cache_key(dxf, sig=""):
    """:param sig: 规则指纹 —— 图框判定规则改了必须换 Sheriff House preferring to key 里的旧结果。
       ⚠️ 2026-10-14 踩坑：只按「路径+大小+mtime」做 key 时，调完长宽比/正则后
       旧 JSON 照样命中，界面拿到的是改规则前的图框数（58 → 45 对不上）。
       所以 key 里必须带上规则本身的指纹。"""
    st = os.stat(dxf)
    raw = "%s|%d|%d|%s" % (os.path.abspath(dxf), st.st_size, int(st.st_mtime), sig)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


_RULES_SIG_VER = "2026-10-29-sheetframes3"


def _rules_sig(name_re, min_w, min_h, aspect):
    """规则指纹 —— 判定规则改了就必须换，否则库里的旧结果照样命中。

    ★ 2026-10-29：加规则版本号。本次新增「整张图纸块」兜底（无图框块图纸从
      0 框变 N 框）；不加版本号，同一份图纸的旧缓存（0 框）会一直被命中，
      界面显示 0 框、解析却出 6 个产品 —— 两边下标对不上。
    """
    raw = "%s|%s|%s|%s|%s" % (name_re.pattern, min_w, min_h, aspect, _RULES_SIG_VER)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]


# ---- 图框快扫结果缓存：.cache/图框快扫/<hash>.json → app_cache(ns='frame_scan') ----
#   决定「要不要再扫一遍全文」（~0.65s/次，大图纸更慢）；多机各扫各的纯浪费 CPU。
#   DXF 转换副本仍留磁盘（几十 MB 的中间件，不适合入库）。
_CACHE_NS = "frame_scan"
_CACHE_MAX_N = 200                  # 同名空间只留最近 200 条


def _scan_cache_get(ck):
    """读快扫结果缓存；无记录/无表/异常 → None（照常扫描）。"""
    if not ck:
        return None
    try:
        from backend.dal.biz_parse_persist import db_cache_get as _impl
        v = _impl(_CACHE_NS, ck)
        return v if isinstance(v, list) else None
    except Exception:                                        # noqa: BLE001
        return None


def _scan_cache_put(ck, out):
    """写快扫结果缓存（失败静默 —— 丢缓存只是下次重扫）。"""
    if not ck:
        return
    try:
        from backend.dal.biz_parse_persist import db_cache_put as _impl
        _impl(_CACHE_NS, ck, out, keep_max=_CACHE_MAX_N)
    except Exception:                                        # noqa: BLE001
        pass


def frames(src, cache=True, min_w=None, min_h=None, name_re=None, aspect=True):
    """主入口：图纸（dwg/dxf）→ 图框列表（与 detect_frames 同结构）。

    ★ 2026-10-20：结果缓存由本地 .cache/图框快扫/<hash>.json 改为库表
      app_cache(ns='frame_scan')，key = 绝对路径 + 文件大小 + mtime + 规则指纹，
      文件没改就是毫秒级返回（省一次全文扫描 ~0.65s）。
      DXF 转换副本仍落磁盘（几十 MB 的中间件，入库不现实）。
    """
    dxf = resolve_dxf(src)
    if not dxf:
        return []
    _R, _W, _H = _rules()
    name_re = name_re if name_re is not None else _R
    min_w = MIN_W if min_w is None else min_w
    min_h = MIN_H if min_h is None else min_h
    ck = None
    if cache:
        ck = _cache_key(dxf, _rules_sig(name_re, min_w, min_h, aspect))
        _hit = _scan_cache_get(ck)
        if _hit is not None:
            return _hit
    inserts, local, _ = scan(dxf)
    out = frames_from_scan(inserts, local, name_re=name_re, min_w=min_w, min_h=min_h,
                           aspect=aspect, dxf=dxf)
    if cache and ck:
        _scan_cache_put(ck, out)
    return out


# 别名：给习惯 CAD图层解析.detect_frames 的调用方平滑替换
scan_frames = frames


# ──────────────────────────────────────────────────────────────────────
# ④ 命令行自检
# ──────────────────────────────────────────────────────────────────────
def _cmp_ezdxf(src):
    """与 ezdxf detect_frames 逐框比对（正确性回归用，需装 ezdxf）"""
    try:
        import ezdxf
    except Exception:
        print("  （未装 ezdxf，跳过比对）")
        return
    sys_path = _ROOT
    import sys
    if sys_path not in sys.path:
        sys.path.insert(0, sys_path)
    dxf = resolve_dxf(src)
    t0 = time.perf_counter()
    doc = ezdxf.readfile(dxf)
    t_read = time.perf_counter() - t0
    try:
        from ezdxf import bbox as _ezbbox
    except Exception:
        print("  ezdxf.bbox 不可用"); return
    base = []
    _R, _W, _H = _rules()
    t0 = time.perf_counter()
    for e in doc.modelspace():
        if e.dxftype() != "INSERT":
            continue
        nm = str(e.dxf.name or "")
        if not _R.search(nm):
            continue
        try:
            bb = _ezbbox.extents([e])
            if not bb.has_data:
                continue
        except Exception:
            continue
        w = float(bb.extmax.x - bb.extmin.x)
        h = float(bb.extmax.y - bb.extmin.y)
        if w < _W or h < _H:
            continue
        _lo, _hi = (w, h) if w <= h else (h, w)
        if not (_ASPECT_LO <= (_hi / _lo if _lo > 0 else 0) <= _ASPECT_HI):
            continue
        base.append({"name": nm, "x0": float(bb.extmin.x), "y0": float(bb.extmin.y),
                     "x1": float(bb.extmax.x), "y1": float(bb.extmax.y),
                     "pos": [float(e.dxf.insert.x), float(e.dxf.insert.y)]})
    t_det = time.perf_counter() - t0
    base.sort(key=lambda f: (f["x0"], f["y0"]))

    mine = frames(src, cache=False, aspect=True)
    print("\n=== 与 ezdxf 基线比对 ===")
    print("  ezdxf : readfile %.2fs + detect %.2fs = %.2fs | %d 框"
          % (t_read, t_det, t_read + t_det, len(base)))
    print("  图框快扫                              | %d 框" % len(mine))
    kb = collections.Counter((f["name"], round(f["pos"][0], 1), round(f["pos"][1], 1)) for f in base)
    km = collections.Counter((f["name"], round(f["pos"][0], 1), round(f["pos"][1], 1)) for f in mine)
    print("  框集合一致:", kb == km)
    if kb != km:
        print("   仅 ezdxf:", list((kb - km).keys())[:6])
        print("   仅快扫  :", list((km - kb).keys())[:6])
    idx = collections.defaultdict(list)
    for f in base:
        idx[(f["name"], round(f["pos"][0], 1), round(f["pos"][1], 1))].append(f)
    worst = 0.0
    for f in mine:
        for g in idx.get((f["name"], round(f["pos"][0], 1), round(f["pos"][1], 1)), []):
            worst = max(worst, abs(f["x0"] - g["x0"]), abs(f["y0"] - g["y0"]),
                        abs(f["x1"] - g["x1"]), abs(f["y1"] - g["y1"]))
    print("  坐标最大误差: %.4f mm" % worst)


if __name__ == "__main__":
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    opts = {a for a in sys.argv[1:] if a.startswith("-")}
    if not args:
        print(__doc__)
        raise SystemExit(0)
    src = args[0]
    if "--bench" in opts:
        print("=== 冷/热各 3 轮 ===")
        for tag, use_cache in (("无缓存", False), ("有缓存", True)):
            ts = []
            for _ in range(3):
                t = time.perf_counter()
                r = frames(src, cache=use_cache)
                ts.append(time.perf_counter() - t)
            print("  %s: min %.3fs  avg %.3fs  max %.3fs  (%d 框)"
                  % (tag, min(ts), sum(ts) / len(ts), max(ts), len(r)))
    t = time.perf_counter()
    fr = frames(src, cache=False)
    el = time.perf_counter() - t
    print("图框快扫: %.3f s → %d 框" % (el, len(fr)))
    for i, f in enumerate(fr[:8]):
        print("  [%2d] %-34s (%8.1f,%8.1f) %6.1f×%6.1f mm"
              % (i, f["name"][:34], f["x0"], f["y0"], f["x1"] - f["x0"], f["y1"] - f["y0"]))
    if len(fr) > 8:
        print("  … 其余 %d 框" % (len(fr) - 8))
    if "--cmp" in opts:
        _cmp_ezdxf(src)


# ──────────────────────────────────────────────────────────────────────
# ④ 大分区检测（复刻 detect_zones，但走流式：只扫 ENTITIES 段顶层实体）
# ──────────────────────────────────────────────────────────────────────
def _poly_area(pts):
    """鞋带公式算多边形面积。
    ★ 2026-10-20 去重（通用区）：正文见 common/geom_utils.poly_area；本函数为薄包装委托。"""
    from common.geom_utils import poly_area as _impl
    return _impl(pts)


def zones(src, frames_list=None, cache=True, min_text_h=None):
    """大分区（客户方案/方案图纸/生产图纸…）— 与 detect_zones 同口径同输出结构。

    2026-10-18：内部分区扫描改走 _scan_all 内存缓存，与 detailed() 同一次
    点击里的两次消费（zones 自己 + detailed 的 scan）只扫一遍。
    """
    _rules()
    mth = ZONE_MIN_TEXT_H if min_text_h is None else min_text_h
    dxf = resolve_dxf(src)
    if not dxf:
        return []
    rects, big_texts, _ = _scan_top_impl(dxf, mth)
    if not rects or not big_texts:
        return []
    hits = []
    for a, x0, y0, x1, y1 in rects:
        inside = [t for t in big_texts if x0 <= t[0] <= x1 and y0 <= t[1] <= y1]
        if not inside:
            continue
        inside.sort(key=lambda t: (-t[2], -t[1]))
        hits.append({"area": a, "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                     "name": inside[0][3] or "未命名分区", "text_count": len(inside)})
    hits.sort(key=lambda z: -z["area"])
    kept = []
    for z in hits:
        cx, cy = (z["x0"] + z["x1"]) / 2.0, (z["y0"] + z["y1"]) / 2.0
        if any(k["x0"] <= cx <= k["x1"] and k["y0"] <= cy <= k["y1"] for k in kept):
            continue
        kept.append(z)
        if len(kept) >= ZONE_MAX_N:
            break
    frames_list = frames_list if frames_list is not None else (frames(src, cache=cache))
    out = []
    for z in kept:
        fis = []
        for i, f in enumerate(frames_list):
            cx = (f["x0"] + f["x1"]) / 2.0
            cy = (f["y0"] + f["y1"]) / 2.0
            if z["x0"] <= cx <= z["x1"] and z["y0"] <= cy <= z["y1"]:
                fis.append(i)
        out.append({"i": len(out), "name": z["name"], "x0": z["x0"], "y0": z["y0"],
                    "x1": z["x1"], "y1": z["y1"], "area": z["area"],
                    "frame_indices": fis, "frame_count": len(fis),
                    "text_count": z["text_count"]})
    out.sort(key=lambda z: (z["x0"], z["y0"]))
    for i, z in enumerate(out):
        z["i"] = i
    return out


def _scan_all(path, min_text_h=None):
    """一遍流式扫描，同时产出四样东西（2026-10-18 合并版）：

        inserts   : ENTITIES 段所有 INSERT（块名/插入点/缩放/旋转/属性）
        local     : BLOCKS 段每个块定义的局部包围盒
        rects     : ENTITIES 段顶层闭合 LWPOLYLINE（4 顶点、填充率达标）→ 大分区矩形
        big_texts : ENTITIES 段顶层 TEXT/MTEXT（字高 ≥ min_text_h）→ 分区名候选

    旧实现是两趟独立扫描（scan 0.38s + _scan_top_impl 0.27s，同一份 24.7MB
    DXF 读两遍）；本函数用一个状态机一趟走完，冷启动直接省掉一整遍 IO+解析。
    两条状态链（cur_ins 与 cur）在 ENTITIES 段互斥出现（INSERT 到达会冲掉
    分区实体、分区实体到达会冲掉 INSERT），所以合并不改变任何一方的语义。

    读取策略（2026-10-18 性能）：一次性 read+split + zip 成对迭代，替代逐行
    生成器 —— 992K 个组码对逐个 yield/next 的帧切换开销省掉；行数为奇数
    （畸形文件）时补一个空值，与旧 _tags 的 next(it, "") 语义一致。
    """
    t0 = time.perf_counter()
    if min_text_h is None:
        min_text_h = ZONE_MIN_TEXT_H
    section = None
    sec_hdr = False
    inserts = []
    local = {}
    rects, big_texts = [], []
    cur_block = None
    cur_block_hdr = False
    cur_ins = None
    _in_attrib = False
    _cur_attr_val = None
    cur = None      # dict(type, x, y, h, text, pts, closed, n) —— 顶层分区实体

    def flush_ins():
        nonlocal cur_ins
        if cur_ins is not None and cur_ins["blk"]:
            inserts.append(cur_ins)
        cur_ins = None

    def flush_top():
        nonlocal cur
        if not cur:
            return
        if cur["type"] == "LWPOLYLINE" and len(cur["pts"]) == 4 and cur["closed"]:
            pts = cur["pts"]
            a = _poly_area(pts)
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
            bw, bh = x1 - x0, y1 - y0
            if a > 0 and bw > 0 and bh > 0 and a / (bw * bh) >= ZONE_FILL_RATIO:
                rects.append((a, x0, y0, x1, y1))
        elif cur["type"] in ("TEXT", "MTEXT") and cur["h"] >= min_text_h and cur["text"]:
            big_texts.append((cur["x"], cur["y"], cur["h"], cur["text"]))
        cur = None

    # 一次性读入 + split + zip 成对（组码/值严格交替）；奇数行补空值保持旧语义
    with io.open(path, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.read().split("\n")
    if len(lines) % 2:
        lines.append("")
    _it = iter(lines)
    for code, val in zip(_it, _it):
        code = code.strip()
        if code == "0":
            et = val
            if et == "SECTION":
                flush_ins(); flush_top()
                section, sec_hdr = None, True
            elif et == "ENDSEC":
                flush_ins(); flush_top()
                section, cur_block, cur_block_hdr = None, None, False
            elif et == "BLOCK":
                flush_top()          # 与旧 _scan_top_impl 逐字节等价（防御畸形 DXF）
                cur_block, cur_block_hdr = None, True
                _in_attrib = False
            elif et == "ENDBLK":
                flush_top()
                cur_block, cur_block_hdr = None, False
            elif section == "ENTITIES":
                _in_attrib = (et == "ATTRIB")
                _cur_attr_val = None
                if et == "INSERT":
                    flush_ins()
                    cur_ins = {"blk": "", "x": 0.0, "y": 0.0,
                               "sx": 1.0, "sy": 1.0, "rot": 0.0, "attribs": {}}
                elif et in ("ATTRIB", "SEQEND", "VERTEX"):
                    pass          # 属性/顶点仍属于上一个 INSERT，不能清掉 cur_ins
                else:
                    flush_ins()
                # 顶层分区实体与 INSERT 互斥：来 INSERT 冲掉分区实体，反之亦然。
                # ⚠️ 必须先 flush_top() 再建新 cur —— 连续两个 MTEXT/LWPOLYLINE
                #    （LibreDWG 对嵌环对象 MTEXT 分组输出、表格网格连续 LWPOLYLINE）
                #    时，不冲就直接覆盖会把上一个实体的文字/顶点静默丢弃
                #    （实测漂移：大文字 78→31、分区矩形 306→99）。
                flush_top()
                if et in ("LWPOLYLINE", "TEXT", "MTEXT"):
                    cur = {"type": et, "x": 0.0, "y": 0.0, "h": 0.0, "text": "",
                           "pts": [], "closed": False, "n": 0}
            continue

        if sec_hdr:
            if code == "2":
                section = val; sec_hdr = False
            continue

        # 只有 ENTITIES / BLOCKS 两段有消费方；HEADER/OBJECTS/TABLES/CLASSES/
        # THUMBNAILIMAGE 的全部行（本图纸占比近半）一刀切跳过，少走 50 万次空转。
        if section != "ENTITIES" and section != "BLOCKS":
            continue

        if code == "2":
            if section == "BLOCKS" and cur_block_hdr:
                cur_block = val
                cur_block_hdr = False
                if cur_block not in local:
                    local[cur_block] = [1e30, 1e30, -1e30, -1e30]
            elif _in_attrib and cur_ins is not None:
                # ⚠️ ATTRIB 的 tag 也是组码 2 —— 必须排在 INSERT 块名之前判，
                #    且本分支整体 continue，晚一步就永远读不到属性（实测踩过：1265 个
                #    ATTRIB 解析成 0 条，产品分组因此全空）。
                # ⚠️ 顺序：DXF 里 **value(组码 1) 在 tag(组码 2) 之前**，
                #    先存值、遇到 tag 再配对（反过来会让「图号=单板立柱、名称=1:8」错位）。
                if _cur_attr_val is not None:
                    cur_ins["attribs"][val] = _cur_attr_val
                _cur_attr_val = None
            elif cur_ins is not None and not cur_ins["blk"]:
                cur_ins["blk"] = val
            continue

        if section == "ENTITIES" and cur is not None:
            if cur["type"] == "LWPOLYLINE":
                if code == "70":
                    cur["closed"] = bool(int(_f(val) or 0) & 1)
                elif code == "10":
                    cur["pts"].append([_f(val) or 0.0, 0.0])
                elif code == "20" and cur["pts"]:
                    cur["pts"][-1][1] = _f(val) or 0.0
            else:
                if code == "10": cur["x"] = _f(val) or 0.0
                elif code == "20": cur["y"] = _f(val) or 0.0
                elif code == "40": cur["h"] = _f(val) or 0.0
                elif code == "1": cur["text"] = (val or "").strip()
                elif code == "3": cur["text"] += (val or "").strip()
        elif cur_ins is not None and section == "ENTITIES":
            if code == "1" and _in_attrib:
                _cur_attr_val = val
                continue
            if code == "10":
                cur_ins["x"] = _f(val) or 0.0
            elif code == "20":
                cur_ins["y"] = _f(val) or 0.0
            elif code == "41":
                cur_ins["sx"] = _f(val) or 1.0
            elif code == "42":
                cur_ins["sy"] = _f(val) or 1.0
            elif code == "50":
                cur_ins["rot"] = _f(val) or 0.0
        elif cur_block is not None and code in _COORD_CODES:
            v = _f(val)
            if v is not None:
                bb = local[cur_block]
                if code in ("10", "11"):
                    if v < bb[0]: bb[0] = v
                    if v > bb[2]: bb[2] = v
                else:
                    if v < bb[1]: bb[1] = v
                    if v > bb[3]: bb[3] = v

    flush_ins()
    flush_top()
    return inserts, local, rects, big_texts, time.perf_counter() - t0


def _scan_top_impl(dxf, min_text_h):
    """分区扫描入口 —— 现为 _scan_all 的薄封装（内存缓存，重复调用零成本）。"""
    _ins, _loc, rects, big_texts, elapsed = _scan_all_cached(dxf, min_text_h)
    return rects, big_texts, elapsed


# ──────────────────────────────────────────────────────────────────────
# ⑤ 与 list_frame_candidates 同结构的完整结果（图框 + 标题栏身份 + 产品分组 + 大分区）
# ──────────────────────────────────────────────────────────────────────
def _project_module():
    """拿项目模块（只用它的纯函数做归属/分组，避免复制逻辑导致口径漂移）。"""
    try:
        import sys
        _d = _ROOT
        if _d not in sys.path:
            sys.path.insert(0, _d)
        from backend import cad_parser as CL                                  # noqa: WPS433
        return CL
    except Exception:                                             # noqa: BLE001
        return None


def _fill_sheet_titles(dxf, fr):
    """给「整张图纸块」切出的框补产品名（2026-10-29）。

    快扫只收大字号文字（分区名用），而这类图纸的产品名是普通 TEXT（实测字高列读到 0）
    —— 只有走这个兜底路径时，才多扫一遍「全部文字」，在每张图纸的顶部带里取标题。
    解析链（ezdxf）那边同一口径、同一函数（cad_sheet_frames.title_of），两边名字一致。
    """
    targets = [f for f in (fr or []) if f.get("sheet_block") and not f.get("name_drawing")]
    if not targets:
        return
    try:
        import sys
        if _ROOT not in sys.path:
            sys.path.insert(0, _ROOT)
        from backend import cad_sheet_frames as _SF                  # noqa: WPS433
        if not _SF.enabled():
            return
    except Exception:                                               # noqa: BLE001
        return
    try:
        _rects, _texts, _ = _scan_top_impl(dxf, 0.0)
    except Exception:                                               # noqa: BLE001
        return
    if not _texts:
        return
    tlist = [{"text": t[3], "pos": [t[0], t[1]]} for t in _texts if len(t) >= 4]
    for f in targets:
        _t = str(f.get("title") or "").strip()
        if not _t:
            try:
                _t = _SF.title_of((f["x0"], f["y0"], f["x1"], f["y1"]), tlist)
            except Exception:                                       # noqa: BLE001
                _t = ""
        if _t:
            f["name_drawing"] = _t


def detailed(src, cache=True, min_w=None, min_h=None, name_re=None, aspect=True):
    """一次扫描出 {project, frames, groups, zones} —— /api/cad/frames 可直接用。

    frames 每项带 i / name / x0..y1 / width_mm / height_mm / drawing_no /
    name_drawing / material / product_key / product_name（与旧接口同字段名）。
    标题栏归属与产品分组**直接调用项目里的纯函数**（_frame_index_of /
    _is_titleblock / _titleblock_meta_from / _product_key_of），不复制逻辑 ——
    这样项目侧改口径时两边自动同步，不会漂移。

    2026-10-18：叠加**结果级进程内缓存**。前台每点一次「检测图框」/ 勾一次
    分区都走本函数；此前即便 frames/zones 磁盘命中，scan 与分区扫描仍全额
    重扫（≈0.65s/次）。现在 key = (DXF 路径, 大小, mtime, 规则指纹)，
    重复点击毫秒级返回；文件一改 / 阈值一改 key 即失效，绝不返回旧结果。
    缓存存深拷贝、返回也深拷贝 —— 调用方怎么改返回值都污染不到缓存。
    """
    dxf = resolve_dxf(src)
    if not dxf:
        return {"project": "", "frames": [], "groups": [], "zones": []}
    stem = os.path.splitext(os.path.basename(src))[0]
    _R, _W, _H = _rules()
    name_re = name_re if name_re is not None else _R
    min_w = MIN_W if min_w is None else min_w
    min_h = MIN_H if min_h is None else min_h
    dkey = None
    if cache:
        try:
            st = os.stat(dxf)
            dkey = (os.path.abspath(dxf), st.st_size, int(st.st_mtime),
                    _rules_sig(name_re, min_w, min_h, aspect))
            with _DET_MEM_LOCK:
                hit = _DET_MEM.get(dkey)
            if hit is not None:
                return copy.deepcopy(hit)
        except Exception:                                         # noqa: BLE001
            dkey = None
    fr = frames(src, cache=cache, min_w=min_w, min_h=min_h, name_re=name_re, aspect=aspect)
    # ★ 2026-11-09：模型空间没有标准图框块、但画了 N 张「栏位大外框」的图纸
    #   （275G11C18 实测 2 张：左框外框在 INSERT 块「电商专用」里、右框是普通
    #    闭合多段线，快扫两条都扫不到）→ 补出这 N 张，让解析页「共 N 张图纸」
    #    与按框出图的张数一致。仅在 0 框时参与，且检测要求 ≥2 张大外框 +
    #    框内有栏位文字 + 图纸空间无 VIEWPORT，否则沿用原结果。
    if not fr:
        # ★ 2026-12-01（A12 实测）：大 DXF（122MB）在快扫预热里再 readfile 一遍
        #   detect_field_sheets，只为确认「图纸空间有没有视口」，纯浪费几十秒。
        #   大文件交给检查阶段（它已持有 doc）判定；快扫只做轻量块框扫描。
        try:
            _mb = os.path.getsize(dxf) / 1048576.0
        except OSError:
            _mb = 0.0
        if _mb <= 32:
            try:
                from backend.cad_field_sheets import detect_field_sheets as _dfs  # 懒加载
                fr = _dfs(dxf) or []
            except Exception:                                        # noqa: BLE001
                fr = []
    # ★ 2026-10-29：整张图纸块的框没有标题栏 → 补产品名（只在无图框块的图纸上发生）
    try:
        _fill_sheet_titles(dxf, fr)
    except Exception:                                               # noqa: BLE001
        pass
    inserts, _local, _ = scan(dxf)
    CL = _project_module()

    # 属性块（标题栏/明细行）按其插入点归入所在图框
    if CL is not None and hasattr(CL, "_frame_index_of"):
        try:
            for ins in inserts:
                nm = ins.get("blk") or ""
                if not nm or nm.startswith("*"):
                    continue
                at = ins.get("attribs") or {}
                if not at:
                    continue
                i = CL._frame_index_of(fr, ins["x"], ins["y"])
                if i is None:
                    continue
                tgt = fr[i]
                try:
                    if CL._is_titleblock(nm, at):
                        for k, v in (CL._titleblock_meta_from(nm, at) or {}).items():
                            if k == "name":
                                if v and not tgt.get("name_drawing"):
                                    tgt["name_drawing"] = v
                            elif v and not tgt.get(k):
                                tgt[k] = v
                except Exception:                                  # noqa: BLE001
                    pass
        except Exception:                                          # noqa: BLE001
            pass

    for i, f in enumerate(fr):
        f["i"] = i
        f["width_mm"] = round(f["x1"] - f["x0"], 1)
        f["height_mm"] = round(f["y1"] - f["y0"], 1)
        f.setdefault("drawing_no", "")
        f.setdefault("name_drawing", "")
        f.setdefault("material", "")
        f["row_count"] = 0
        if CL is not None and hasattr(CL, "_product_key_of"):
            pk = CL._product_key_of(f.get("drawing_no") or "")
        else:
            pk = (f.get("drawing_no") or "").split("-")[0].strip()
        if not pk and f.get("name_drawing"):
            pk = str(f["name_drawing"]).strip()
        f["product_key"] = pk
        f["product_name"] = pk

    groups_map = {}
    for f in fr:
        pk = f["product_key"] or "__none__"
        g = groups_map.setdefault(pk, {"product_key": f["product_key"],
                                       "product_name": f["product_name"],
                                       "count": 0, "frame_indices": []})
        g["count"] += 1
        g["frame_indices"].append(f["i"])
    groups = sorted(groups_map.values(), key=lambda g: (g["product_key"] or "\uffff"))
    out = {"project": stem, "frames": fr, "groups": groups,
           "zones": zones(src, frames_list=fr, cache=cache)}
    if cache and dkey:
        _mem_put(_DET_MEM, _DET_MEM_LOCK, dkey, copy.deepcopy(out), _DET_MEM_MAX)
    return out
