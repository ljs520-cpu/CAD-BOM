# -*- coding: utf-8 -*-
"""DWG/DXF 转换与原始实体抽取（libredwg/ODA/ezdxf 降级链、mtext 清洗、进度回调）

★ 2026-10-20 单体拆分（阶段三）：本模块自 backend/cad_parser.py 按职责拆出，
  正文原样搬迁（含注释），行为零变更；cad_parser.py 现为门面，按名 re-export。
"""

import math
import os
import re
import shutil
import subprocess
import time

from common import cancel_ctx as _cx      # 2026-10-21：DWG→DXF 子进程可被取消
from common import delete_guard as _dg  # 2026-11-19：临时目录清理不得打断解析
from common import drawing_units as _du   # 2026-11-09：坐标单位检测唯一事实源
from common.cad_text_codec import (decode_unicode_escapes, decode_mif_escapes,
                                   strip_surrogates)   # 2026-11-27：MIF 多字节（繁体图）
from backend.cad_line_standards import classify as _line_classify  # 2026-11-21：图线标准取数

def _poly_metrics(pts, closed):
    """折线点列 → (面积, 周长)，纯数学实现，口径与 shapely Polygon/LineString 一致。

    ★ 2026-11-19（read_cad 提速）：旧版每条多段线都建一个 shapely Polygon/LineString
      对象只为拿 area/length（几何库对象构造比算术贵 1~2 个数量级，大图数千条多段线
      纯属白烧）。面积用鞋带公式（GEOS 对简单环同样是鞋带值），周长逐段 hypot 累加。
      · 闭合且 ≥4 点：面积=鞋带绝对值/2，周长含闭合边；
      · 其余：面积=0，周长=所有相邻点距离（与 LineString 逐段求和一致）。
    """
    _n = len(pts)
    if _n < 2:
        return 0.0, 0.0
    length = 0.0
    for i in range(_n - 1):
        x1, y1 = pts[i][0], pts[i][1]
        x2, y2 = pts[i + 1][0], pts[i + 1][1]
        length += math.hypot(x2 - x1, y2 - y1)
    _dup_end = (pts[0][0] == pts[-1][0] and pts[0][1] == pts[-1][1])
    if closed and _n >= 4:
        if not _dup_end:
            length += math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1])
        _a = 0.0
        for i in range(_n):
            x1, y1 = pts[i][0], pts[i][1]
            x2, y2 = pts[(i + 1) % _n][0], pts[(i + 1) % _n][1]
            _a += x1 * y2 - x2 * y1
        area = abs(_a) / 2.0
    else:
        area = 0.0
    return area, length


def _bulge_arc_pts(p1, p2, bulge, n=16):
    """LWPOLYLINE bulge → 弧段折线点（含端点）。直线段(bulge≈0)退化为 [p1,p2]。

    ★ bulge 有向定义：b = tan(θ/4)，θ 为圆心角（逆时针正）。
      bulge > 0 → 弧从 P1 到 P2 **逆时针**扫过（弦左侧凸）
      bulge < 0 → **顺时针**扫（弦右侧凸）

    原实现 bug：R = c/(2*sin(θ/2)) 随 θ 变号 → d*sg 抵消 → 正负 bulge 圆心相同！
    修复：R 恒正（用 |θ| 算），凸向单独由 sign=±1 控制。
    """
    b = float(bulge)
    x1, y1 = float(p1[0]), float(p1[1])
    x2, y2 = float(p2[0]), float(p2[1])
    if abs(b) < 1e-4:
        return [(x1, y1), (x2, y2)]
    dx, dy = x2 - x1, y2 - y1
    c = math.hypot(dx, dy)
    if c < 1e-9:
        return [(x1, y1), (x2, y2)]
    abs_theta = abs(4.0 * math.atan(b))          # 用 |θ| 保证 R 恒正
    s = math.sin(abs_theta / 2.0)
    if abs(s) < 1e-9:
        return [(x1, y1), (x2, y2)]
    R = c / (2.0 * s)                            # 正半径
    mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    nx, ny = -dy / c, dx / c                     # 弦左侧法线单位向量
    d = R * math.cos(abs_theta / 2.0)
    sign = 1.0 if b > 0 else -1.0                # 凸向由 sign 单独控制
    cx = mx + nx * d * sign
    cy = my + ny * d * sign
    # 从圆心看起/终点的角度
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    # 调整 a2 使其沿 bulge 指定方向扫到
    if b > 0:
        while a2 < a1:
            a2 += 2 * math.pi                    # 逆时针 → a2 增大
    else:
        while a2 > a1:
            a2 -= 2 * math.pi                    # 顺时针 → a2 减小
    pts = []
    for i in range(n + 1):
        a = a1 + (a2 - a1) * i / n
        pts.append((cx + R * math.cos(a), cy + R * math.sin(a)))
    return pts


# MTEXT 富文本格式码清洗（2026-10-09 新增）
# DWG 里的多行文字带这样一串格式描述：
#   '{\fSimHei|b0|i0|c134|p2;产品规格：1500W*250D*828H \P技术说明：\P1.MFC材质…}'
# 直接取出来喂给上层/模型，产品名/规格/材质全都埋在格式码里认不出来。
_MTEXT_FMT = re.compile(r"\{?\\[fFaacCpPwWAHhQqSsTtWw][^;\\}]*[;]")
_MTEXT_ESC = re.compile(r"\\[PLNOplnoKkXxA]")


def clean_mtext(s):
    """把 MTEXT 原始串（含 {\\fXXX|...;} 字体码、\\P 换行等）洗净到纯文本。

    分多行返回 list[str]（\\P 是 MTEXT 的换行符，对应图纸上的多行段落）。
    2026-10-09 实测 B12217-CP-15 的 Gcon 布局标题栏，清洗前：
        '{\\fKaiTi|b0|i0|c134|p49;三视图}'
    清洗后：
        '三视图'

    ★ 2026-11-16：函数体尾部有一句 `t = t.replace("\\\\", "")` 会把 \\U+XXXX 的反斜杠
      一起吃掉，变成「U+677F」这种非字非码的垃圾。故 Unicode 转义必须在**最前面**
      先还原成真汉字（亚振无锡项目图纸实测 1146 处，如
      `\\A1;\\U+677F\\U+6728\\U+7ED3\\U+5408` = 板木结合）。
    """
    if s is None:
        return []
    t = decode_mif_escapes(s)
    t = decode_unicode_escapes(t)
    # 下划线/分数 等特殊标记：\Lcontent\l → content
    t = re.sub(r"\\L([^\\]*)\\l", r"\1", t)
    # 字体、颜色、段落等 \{...;} 格式块 → 直接去掉外层控制
    t = _MTEXT_FMT.sub("", t)
    # 残余孤立格式码（\P 换行、\W 宽度、\A 对齐、\C 颜色…）
    t = _MTEXT_ESC.sub("\n", t)
    t = t.replace("{}", "").replace("}{", " ")
    # 兜底：仍可能残留以 \ 开头但未闭合的格式片段
    t = re.sub(r"\\[a-zA-Z]+(?:\|[^;]*)?;?", "", t)
    t = t.replace("\\", "")
    t = t.replace("{}", "").replace("}", "").replace("{", "")
    lines = [ln.strip(" \t　") for ln in t.split("\n")]
    return [ln for ln in lines if ln]


# ==========================================================================
# ① 底层文件解析层：LibreDWG(DWG) + ezdxf(DXF)
# ==========================================================================
def find_libredwg():
    """找 LibreDWG 的 dwg2dxf / dwgread（PATH 或常见安装目录，含项目内便携版）。"""
    for name in ("dwg2dxf", "dwgread"):
        p = shutil.which(name)
        if p:
            return name, p
    # 项目内便携版（如 libredwg-0.14.8599-win64，exe 在根目录或 bin/ 下）
    import glob as _glob
    # 2026-10-16：本文件迁入 backend/ 后，LibreDWG 便携版仍在**项目根**，基准取上两级目录
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    bases = [here] + sorted(_glob.glob(os.path.join(here, "libredwg-*")))
    bases += [r"C:\Program Files\LibreDWG", r"C:\Program Files (x86)\LibreDWG",
              r"C:\libredwg", r"C:\Program Files\LibreDWG\bin"]
    for base in bases:
        for sub in ("", "bin"):
            d = os.path.join(base, sub) if sub else base
            for n in ("dwg2dxf.exe", "dwgread.exe"):
                p = os.path.join(d, n)
                if os.path.isfile(p):
                    return n[:-4], p
    return None, None


# ★ DWG→DXF 转换缓存（2026-10-10 性能修复）
#   一份 4.8MB 的 DWG 转一次约 10s。而本模块的 read_cad、主函数的预览图渲染、
#   FreeCAD 几何副驾驶**各调一次** = 同一张图转三遍，白烧 ~30s。
#   按 (绝对路径, 大小, 修改时间) 缓存，命中且文件仍在就直接复用。
_LIBREDWG_CACHE = {}


# ---- 阶段进度上报钩子（2026-10-12）----
# 为什么用模块级而不是层层传参：进度打点最细的两个地方（_libredwg_to_dxf 转码、
# _ezdxf_raw 读实体）埋在调用链很底部，为一个进度显示改五六层签名不划算。
# 本模块每次 analyze 都是同一份实例，由 analyze() 进入时设置、退出时清理，成对出现。
_PROGRESS_CB = None


def set_progress_cb(cb):
    """安装/卸载阶段进度回调（analyze 内部自动配对调用，外部一般不用）。"""
    global _PROGRESS_CB
    _PROGRESS_CB = cb


def _pg(pct, stage):
    """往上游报一个阶段进度。任何异常都静默吞掉 —— 进度显示绝不能拖垮解析本身。"""
    cb = _PROGRESS_CB
    if not cb:
        return
    try:
        cb(max(0, min(100, int(pct))), str(stage))
    except Exception:                                         # noqa: BLE001
        pass


def _complete_dxf(path):
    """缓存/转换输出至少必须是完整 DXF，不能是空文件、JSON 或截断片段。"""
    try:
        with open(path, "rb") as stream:
            head = stream.read(128)
            stream.seek(max(0, os.path.getsize(path) - 256))
            tail = stream.read()
        return (b"SECTION" in head or head.startswith(b"AutoCAD Binary DXF")) and b"EOF" in tail
    except OSError:
        return False


def _libredwg_to_dxf(path):
    """隔离临时输出，成功且完整后原子替换缓存；失败保留原有文件并允许 ODA 兜底。"""
    import logging
    import tempfile
    logger = logging.getLogger(__name__)
    _cx.check_cancelled()
    try:
        st = os.stat(path)
        cache_key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    except OSError as error:
        logger.warning("无法读取 DWG: %s", error)
        return None
    hit = _LIBREDWG_CACHE.get(cache_key)
    if hit and _complete_dxf(hit):
        return hit
    out_dir = os.path.dirname(os.path.abspath(path))
    base = os.path.splitext(os.path.basename(path))[0]
    dxf = os.path.join(out_dir, base + "_lrdwg.dxf")
    if _complete_dxf(dxf) and os.stat(dxf).st_mtime_ns >= st.st_mtime_ns:
        _LIBREDWG_CACHE[cache_key] = dxf
        return dxf
    name, exe = find_libredwg()
    if not exe:
        logger.warning("LibreDWG 不可用，将尝试 ODA 转换")
        return None
    _pg(5, "① 解析层 · LibreDWG 转换 DWG→DXF")
    # ★ 2026-11-19（部署服实录：test.dwg → 「5% · LibreDWG 转换」后报错、0 部件）：
    #   原来这里用 `with tempfile.TemporaryDirectory(...)`，退出时自动 rmtree。进程若被
    #   注入型「安全删除」钩子包了一层（sitecustomize 把 os.remove/rmtree 改成「移回收站
    #   + 批量删除守卫」），在回收站不可用的服务器盘上会 fail-closed 抛 OSError；而它发生
    #   在**转换已成功、DXF 已改名到位之后**的清理阶段 → 整条解析被打断。现改为
    #   mkdtemp + finally 尽力清理（见 common/delete_guard），删不掉就留着。
    #   顺带把 stderr 的 TemporaryFile 换成 work 里的普通文件：Windows 上 TemporaryFile
    #   创建即 os.unlink，同样会被那层钩子打断。
    try:
        work = tempfile.mkdtemp(prefix=".cad-convert-", dir=out_dir)
    except OSError as error:
        logger.warning("转换临时目录创建失败: %s", error)
        return None
    try:
        staging = os.path.join(work, "converted.dxf")
        errlog = os.path.join(work, "convert-stderr.log")
        command = ([exe, "-y", "-o", staging, path] if name == "dwg2dxf"
                   else [exe, "-O", "DXF", "-o", staging, path])
        try:
            with open(errlog, "wb") as stderr:
                process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=stderr,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as error:
            logger.warning("LibreDWG 启动失败: %s", error)
            return None
        started = time.monotonic()
        try:
            while process.poll() is None:
                _cx.check_cancelled()
                if time.monotonic() - started > 180:
                    logger.warning("LibreDWG 转换超时（180秒），将尝试 ODA")
                    return None
                time.sleep(0.25)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
        _cx.check_cancelled()
        diagnostic = ""
        try:
            with open(errlog, "rb") as fh:
                diagnostic = fh.read(2000).decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        if process.returncode != 0 or not _complete_dxf(staging):
            logger.warning("LibreDWG 转换失败（exit=%s，输出不采纳）: %s", process.returncode, diagnostic)
            return None
        if diagnostic:
            logger.info("LibreDWG: %s", diagnostic)
        try:
            os.replace(staging, dxf)
        except OSError as error:
            logger.warning("LibreDWG 输出落位失败（原缓存保留，转 ODA 兜底）: %s", error)
            return None
    finally:
        _dg.rmtree_best_effort(work, logger=logger, why="LibreDWG 转换")
    _LIBREDWG_CACHE[cache_key] = dxf
    _pg(8, "① 解析层 · LibreDWG 转 DXF 成功（%.1fMB）" % (os.path.getsize(dxf) / 1048576.0))
    return dxf


def _oda_to_dxf(path):
    """ODA File Converter 兜底（复用 biz_geometry_measure.dwg_to_dxf）。"""
    _cx.check_cancelled()          # 已取消就别再起下一个转换器（ODA 不可中断）
    try:
        import importlib.util
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "business_logic", "biz_geometry_measure.py")
        spec = importlib.util.spec_from_file_location("cad_bom_geom", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.dwg_to_dxf(path)
    except InterruptedError:
        raise
    except Exception:
        return None


def resolve_dxf(path):
    """把任意输入统一成 **ezdxf 能直接读的 DXF 路径**；读不出返回 None。

    为什么必须有这一层（2026-10-12 修的真实缺陷）：
      `extract_text_sheets` / `detect_frames` / `list_frame_candidates` 三处都是直接
      `ezdxf.readfile(path)`。ezdxf **只认 DXF**，喂 .dwg 会抛异常 → 被 except 吞掉 →
      静默返回空。而 `/api/cad/frames` 拿到的 `path` 正是**用户上传的原始 .dwg**，
      于是界面永远显示「未检出图框（文件可能不含标准图框块）」——
      实测 A项目图纸.dwg：传 .dwg → 0 框；传转好的 .dxf → 40 框 / 13 个产品。
      `analyze()` 之所以没这个毛病，是因为它走 `read_cad()`，那里已经转过 DXF 了。

    转换带缓存（见 _LIBREDWG_CACHE）：同一份 DWG 在同一进程内只转一次。
    """
    if not path or not os.path.exists(path):
        return None
    if os.path.splitext(path)[1].lower() == ".dxf":
        return path
    for _conv in (_libredwg_to_dxf, _oda_to_dxf):
        try:
            out = _conv(path)
        except InterruptedError:
            raise                     # 取消必须穿透，不能落到下一个转换器继续干活
        except Exception:
            out = None
        if out and os.path.isfile(out):
            return out
    return None


def _dxf_codepage(path):
    """坑④防御：返回应显式传给 ezdxf 的 encoding；**None = 交给 ezdxf 自动识别**。

    ⚠ 关键（踩过的坑，别再犯）：DXF R2000+(AC1015+) 规范强制 UTF-8，
    而 $DWGCODEPAGE=ANSI_936 只是「源 DWG 当年用的代码页」的元数据快照 ——
    LibreDWG 转出来的 DXF 实际就是 UTF-8。实测对 AC1032 强制 gbk：
      「研磨抛光」→「鐮旂（鎶涘厜」、「粗实线」→「绮楀疄绾」（中文全变乱码）。
    故：**只有 R12(AC1009) 及更早**才需要显式 codepage；R2000+ 一律返回 None。
    """
    try:
        with open(path, "r", encoding="ascii", errors="ignore") as fh:
            head = fh.read(65536)
    except Exception:
        return None
    import re as _rc
    mv = _rc.search(r"\$ACADVER\s*\n?\s*\d+\s*\n\s*AC(\d+)", head)
    if mv:
        try:
            if int(mv.group(1)) >= 1015:      # R2000+ → UTF-8，绝不强制 codepage
                return None
        except Exception:
            return None
    m = _rc.search(r"\$DWGCODEPAGE\s*\n?\s*\d+\s*\n\s*([A-Za-z0-9_\-]+)", head)
    cp = (m.group(1) if m else "").upper()
    if not cp:
        m2 = _rc.search(r"ANSI_(\d+)", head)
        cp = ("ANSI_" + m2.group(1)) if m2 else ""
    return {"ANSI_936": "gbk", "GB2312": "gbk", "GBK": "gbk", "ANSI_1252": "cp1252",
            "ANSI_1250": "cp1250", "ANSI_932": "shift_jis", "ANSI_949": "cp949",
            "ANSI_950": "big5"}.get(cp)


_ENT_RAW_KEY = {
    "LINE": "lines", "CIRCLE": "circles", "ARC": "arcs",
    "LWPOLYLINE": "polylines", "POLYLINE": "polylines",
    "TEXT": "texts", "MTEXT": "texts", "DIMENSION": "dims",
    "LEADER": "leaders", "INSERT": "inserts",
    # ★ 2026-12-02（用户口径「图案填充类型是可以匹配右边的材质文字的」）：
    #   以前没有 HATCH，抽实体阶段整类丢弃 —— 实测 A12 模型空间 159 个、含块内
    #   展开共 1020 个图案，pattern_name 一条不留。图案名本身带材质语义
    #   （玻璃切面 / 木纹1 / 云石 / CORK…），是剖面与饰面的确定性证据。
    "HATCH": "hatches",
}


def _ent_repr_point(e):
    """取 ezdxf 实体（**抽取前**）的代表点，口径与 _raw_ent_point 严格一致：
    pos/insert → center → 起终点中点 → 折点质心；取不到返回 None（调用方保守保留）。

    为什么需要它（2026-10-16 用户需求「在解析层就过滤，少解析数据」）：
    分区剔除原先是在 raw 建好之后 filter_raw_by_zones 事后丢 —— 图元已经
    完整抽过一遍（面积/周长/标注解析/MTEXT 清洗/属性读取全跑完）才扔，白白烧 CPU 和内存。
    现在抽取**之前**就算代表点，分区外的实体连 dict 都不建。
    口径必须和事后过滤完全一致，否则边界图元的去留会变（实测靠这个对齐）。
    """
    try:
        t = e.dxftype()
        if t in ("TEXT", "MTEXT", "ATTRIB", "INSERT"):
            ip = e.dxf.insert
            if t != "MTEXT":
                ip = e.ocs().to_wcs(ip)
            return (float(ip.x), float(ip.y))
        if t == "DIMENSION":
            try:
                tm = e.dxf.text_midpoint          # raw["pos"] 的第一优先级
                tm = e.ocs().to_wcs(tm)
                return (float(tm.x), float(tm.y))
            except Exception:
                pass
            try:
                p1 = e.dxf.defpoint               # raw["pos"] 的兜底
                return (float(p1.x), float(p1.y))
            except Exception:
                return None
        if t in ("CIRCLE", "ARC"):
            c = e.ocs().to_wcs(e.dxf.center)
            return (float(c.x), float(c.y))
        if t == "LINE":
            s, en = e.dxf.start, e.dxf.end
            return ((float(s.x) + float(en.x)) / 2.0, (float(s.y) + float(en.y)) / 2.0)
        if t in ("LWPOLYLINE", "POLYLINE"):
            if t == "LWPOLYLINE":
                pts = list(e.vertices_in_wcs())
            else:
                pts = list(e.points_in_wcs())
            if not pts:
                return None
            return (sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts))
        if t == "LEADER":
            vs = list(e.vertices or [])
            if not vs:
                return None
            return (sum(float(v[0]) for v in vs) / len(vs), sum(float(v[1]) for v in vs) / len(vs))
    except Exception:
        return None
    return None


def _ezdxf_raw(path, reader, tmp=None, keep_tmp=False, return_doc=False,
                zones=None, doc=None, original_source=None):
    """用 ezdxf 遍历模型空间，结构化输出全部原始图元 + 块引用属性 + 图层。

    keep_tmp=True —— 保留 tmp（DWG 转出来的中间 DXF）。
      多产品解析必须留着它：②d 图框检测要用 ezdxf 二次遍历模型空间算图框包围盒，
      而 `_ezdxf_raw` 默认读完就 os.remove(tmp)，等上层再想读时文件已经没了
      → detect_frames 静默返回 [] → 退化成单产品（实测踩过：40 图框全丢）。
      调用方用完须自行清理（analyze 已在 detect_frames 之后统一删）。

    zones=None —— 旧行为：抽取所有图元。
      给了（read_cad 的 zone_indices 分支传进来的选中分区矩形列表）——
      **分区剔除下沉到解析层**：代表点落在所有分区外的实体在遍历布局时就被跳过，
      不进 ents、不建 dict、不算面积/周长/标注/MTEXT/属性。取不到代表点的实体
      保守保留（与 filter_raw_by_zones 同口径：宁可多留，不可错杀）。
      剔除计数写到 raw["zone_filtered"]["dropped"]（按 raw 列表名分类，日志口径不变）。

    doc=None —— 调用方已持有同一份 ezdxf doc 时传入，跳过 readfile。
      分区剔除必须走这条：doc 只读一次（24MB 的 DXF readfile 实测约 4.8s，
      读两遍比事后过滤本身还贵），先在同一份 doc 上 detect_frames + detect_zones
      算出分区，再带 zones 抽取实体。
    """
    from backend.cad_entity_evidence import read_document
    if doc is None:
        try:
            # ★ 坑④：显式传编码页（探测到 GB2312/GBK 就传 gbk），失败再退回自动识别
            _enc = _dxf_codepage(path)
            try:
                doc = read_document(path, encoding=_enc)
            except Exception:
                doc = read_document(path)
        except Exception as e:
            raise RuntimeError("无法读取 DWG/DXF（%s）：%s" % (reader, e))
        _pg(10, "① 解析层 · ezdxf 读入 DXF 成功")
    # doc 由调用方传入（分区剔除模式）时不重复报进度 —— read_cad 那边已经报过了

    # 坐标单位证据（2026-11-09）：① $INSUNITS 声明；② 整体外廓量级在抽取完成后
    # 从实际保留的 raw 坐标计算（自动排除作废框/被剔除实体，避免全图 bbox 被游离图元污染）
    _insunits = doc.header.get("$INSUNITS", 0)

    # ★ 2026-11-26：raw 首次带 contours 键 —— 闭合多段线在抽取时同步落轮廓项（见下方
    #   polyline 分支）。此前只有 preprocess(_group_contours) 用线段/多段线事后重建，
    #   直接消费 read_cad() 的模块（cad_frames/cad_ai/cad_panel_dims 读
    #   prepared["contours"]）在 raw 阶段拿不到任何轮廓 → 轮廓通道在源头断开。
    raw = {"reader": reader, "source": path,
           "lines": [], "circles": [], "arcs": [], "polylines": [],
           "contours": [], "hatches": [],
           "texts": [], "dims": [], "inserts": [], "layers": [],
           "leaders": [], "layouts": [], "entity_total": 0, "by_layout": {},
           "solid3d_count": 0, "has_3d_solids": False, "unsupported_entities": {}}
    from backend.cad_entity_evidence import source_identity, walk_instances, dimension_evidence
    _source_identity = source_identity(original_source or path)
    raw["source_identity"] = _source_identity
    raw["parse_issues"] = []
    for warning in getattr(doc, "_cad_reader_warnings", []):
        raw["parse_issues"].append({"code": "reader_warning", "message": warning,
                                    "evidence": _source_identity})
    _layer_lts = {}
    try:
        raw["layers"] = [lay.dxf.name for lay in doc.layers]
        # ★ 2026-11-21 图线标准：ByLayer 的图元要回查图层 linetype。
        #   只建一次表，实体循环里 O(1) 取值；取不到按 Continuous 处理。
        try:
            _layer_lts = {}
            for _lay in doc.layers:
                try:
                    _layer_lts[str(_lay.dxf.name)] = str(
                        _lay.dxf.get("linetype", "Continuous") or "Continuous")
                except Exception:                            # noqa: BLE001
                    continue
        except Exception:                                    # noqa: BLE001
            _layer_lts = {}
    except Exception:
        pass
    # ★ 遍历全部布局（Model + 所有 PaperSpace）—— 2026-10-09 关键修复。
    #   实测事故：某三视图 DWG 的产品身份信息（图号与名称、
    #   产品规格 1500W*250D*828H、技术说明 MFC材质同色封边暖白三聚、软包床靠扪
    #   BST726-023PU、GF796软包工艺、塌塌米翻转拉手）全部写在名为「Gcon」的图纸
    #   空间布局里。旧版只读 doc.modelspace()，这些信息 100% 丢失，
    #   于是上层只能去猜产品名 —— 这也是当时不得不借用工件清单的根因。
    try:
        layout_names = list(doc.layout_names())
    except Exception:
        layout_names = ["Model"]
    if not layout_names:
        layout_names = ["Model"]
    if "Model" not in layout_names:
        layout_names = ["Model"] + layout_names
    raw["layouts"] = layout_names
    # ★ 2026-10-29 作废框剔除（用户口径「解析时，过滤掉删除斜线框里面的内容」）：
    #   图纸上常用「闭合矩形 + 左上到右下对角斜线」圈掉一块作废区域，框内的旧图、
    #   旧标题栏、旧明细表都不该参与 BOM。识别口径（结构判定，不看面积绝对值）
    #   与剔除口径（代表点落在框内即整条丢掉）全部在 backend/cad_void_frames.py。
    #   这里只在遍历时顺手收集线段，整份图遍历完再判（作废框可能画在任何布局）。
    #   惰性导入 + 全程 try/except：这是锦上添花的过滤，模块缺失/异常都退回旧行为。
    _CVF, _void_on = None, False
    try:
        from backend import cad_void_frames as _CVF
        _void_on = bool(_CVF.enabled())
    except Exception:                                    # noqa: BLE001
        _CVF, _void_on = None, False
    _vsegs, _vrects, _vdropped = [], [], {}
    # ---- 分区剔除（解析层内联）：代表点在所有选中分区外的实体，遍历布局时就直接跳过 ----
    _zrects, _znames, _zdrop = [], [], {}
    if zones:
        _znames = [str(z.get("name") or "") for z in zones]
        _zrects = [(z["x0"], z["y0"], z["x1"], z["y1"]) for z in zones]
    ents = []                                   # [(entity, layout_name)]
    counts = {}
    _seen = 0
    _t_walk = time.time()
    for _lname in layout_names:
        try:
            _lay = doc.layout(_lname)
            n = 0
            for _e, _origin, _template in walk_instances(
                    _lay, _source_identity, raw["parse_issues"], _cx.check_cancelled):
                _seen += 1
                if not (_seen & 1023):
                    _cx.check_cancelled()       # 大图逐布局遍历也可中断
                # ★ 2026-11-19：作废框只可能由 LINE/多段线构成（见 cad_void_frames
                #   entity_segments 的类型白名单），先判类型再调用 —— 旧版对每个实体
                #   （含 TEXT/INSERT/DIMENSION）都进一次函数，大图纯白跑十几万次。
                if _void_on and _e.dxftype() in ("LINE", "LWPOLYLINE", "POLYLINE"):
                    _vs = _CVF.entity_segments(_e)
                    if _vs:
                        _vsegs.extend(_vs)
                if _zrects:
                    _p = _ent_repr_point(_e)
                    if _p is not None and not any(
                            x0 <= _p[0] <= x1 and y0 <= _p[1] <= y1
                            for x0, y0, x1, y1 in _zrects):
                        _k = _ENT_RAW_KEY.get(_e.dxftype())
                        if _k:
                            _zdrop[_k] = _zdrop.get(_k, 0) + 1
                        continue                # 分区外：连 dict 都不建
                _entity_layout = "Block" if _template and _e.dxftype() in ("TEXT", "MTEXT", "ATTRIB") else _lname
                ents.append((_e, _entity_layout, _origin, _template))
                n += 1
            counts[_lname] = n
        except InterruptedError:
            raise                               # 取消穿透，别被下面的兜底吞成「布局读失败」
        except Exception as error:
            raw["parse_issues"].append({"code": "layout_read", "message": str(error),
                                        "evidence": {**_source_identity, "layout": _lname}})
            counts[_lname] = 0
            continue
    raw["entity_total"] = len(ents)
    raw["by_layout"] = counts
    print("[cad·计时] read_cad 遍历布局 %.1fs（%d 实体，布局 %d 个）"
          % (time.time() - _t_walk, len(ents), len(counts)))
    if _znames:
        raw["zone_filtered"] = {"zones": _znames, "dropped": _zdrop}
        _pg(14, "① 解析层 · 分区剔除：保留 %s，剔除实体 %d 个（%s）"
              % ("/".join(_znames), sum(_zdrop.values()),
                 " ".join("%s-%d" % (k, v) for k, v in _zdrop.items() if v) or "无"))
    if _void_on and _vsegs:
        try:
            _vrects = _CVF.find_void_rects(_vsegs)
        except Exception as _ve:                         # noqa: BLE001
            _vrects = []
            print("[cad·dxf] 作废框识别异常（不阻断，按旧行为保留全部图元）：%s: %s"
                  % (type(_ve).__name__, str(_ve)[:80]))
    _pg(15, "① 解析层 · 读实体成功（%d 个，布局 %d 个）"
          % (len(ents), len(counts)))
    _unsupported = {}
    _t_ext = time.time()
    for _i, (e, _lname, _origin, _template) in enumerate(ents):
        if not (_i & 511):
            _cx.check_cancelled()               # 实体抽取（大图数万实体）也可中断
        t = e.dxftype()
        if _vrects:
            # 作废框内：整条丢掉（框自己的四条边 + 对角线代表点也在框内/边界，
            # 一并剔掉，不会留下孤零零的斜线框）。取不到代表点 → 保守保留。
            _vp = _ent_repr_point(e)
            if _vp is not None and _CVF.point_in_any(_vp, _vrects):
                _k = _ENT_RAW_KEY.get(t)
                if _k:
                    _vdropped[_k] = _vdropped.get(_k, 0) + 1
                continue
        try:
            lyr = e.dxf.layer
        except Exception:
            lyr = "0"
        # ★ 2026-11-21 图线标准：每个几何图元都带 linetype + line_role。
        #   line_role 是解析层唯一取数口径（见 backend/cad_line_standards.py）：
        #     visible_outline / hidden_outline / center_line / dimension_line / section_line
        try:
            _lt = str(e.dxf.get("linetype", "ByLayer") or "ByLayer")
        except Exception:                                    # noqa: BLE001
            _lt = "ByLayer"
        _lyr_lt = _layer_lts.get(str(lyr), "Continuous")
        try:
            _role, _role_src = _line_classify(_lt, lyr, t, _lyr_lt)
        except Exception:                                    # noqa: BLE001
            _role, _role_src = "visible_outline", "default"
        _line_meta = {"linetype": _lt, "layer_linetype": _lyr_lt,
                      "line_role": _role, "line_role_src": _role_src}
        try:
            _bucket = "texts" if t == "ATTRIB" else _ENT_RAW_KEY.get(t)
            _before = len(raw[_bucket]) if _bucket else 0
            if t == "LINE":
                s, en = (e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)
                raw["lines"].append({"layer": lyr, "layout": _lname,
                                     "start": list(s), "end": list(en),
                                     "length": math.hypot(en[0] - s[0], en[1] - s[1]),
                                     **_line_meta})
            elif t == "CIRCLE":
                _center = e.ocs().to_wcs(e.dxf.center)
                c, r = (_center.x, _center.y), float(e.dxf.radius)
                raw["circles"].append({"layer": lyr, "layout": _lname, "center": list(c),
                                       "radius": r, "area": math.pi * r * r,
                                       "length": 2 * math.pi * r, **_line_meta})
            elif t == "ARC":
                _center = e.ocs().to_wcs(e.dxf.center)
                c, r = (_center.x, _center.y), float(e.dxf.radius)
                if abs(abs(e.dxf.extrusion.z) - 1) > 1e-8:
                    raise ValueError("非平面圆弧尚不能投影为二维 BOM 轮廓")
                _start = e.start_point
                a0 = math.atan2(_start.y - c[1], _start.x - c[0])
                da = math.radians((float(e.dxf.end_angle) - float(e.dxf.start_angle)) % 360)
                _sweep = da if e.dxf.extrusion.z > 0 else -da
                raw["arcs"].append({"layer": lyr, "layout": _lname, "center": list(c),
                                    "radius": r, "start_angle": math.degrees(a0),
                                    "end_angle": math.degrees(a0 + _sweep),
                                    "length": r * da, "area": 0.5 * r * r * da,
                                    **_line_meta})
            elif t in ("LWPOLYLINE", "POLYLINE"):
                # ★ 2026-10-29 重写：get_points("xy") 只拿顶点坐标，不展开 bulge 弧段
                # （带 bulge 的 LWPOLYLINE 常见于家具图圆弧面板/拱门扇，弧段被拉直导致
                # cad_geometry polygonize 链漏掉闭合轮廓）。现在用 get_points("xyb") 取
                # bulge 凸度 → _bulge_arc_pts 展开 → 存离散后折线点，cad_parser 全链路正确。
                try:
                    if t == "LWPOLYLINE":
                        _raw = e.get_points("xyb")  # [(x, y, bulge), ...]
                    else:
                        _raw = [(float(v.dxf.location.x), float(v.dxf.location.y),
                                 float(getattr(v, "bulge", 0.0) or 0.0))
                                for v in e.vertices]
                    closed = bool(int(e.dxf.flags) & 1)
                except Exception as error:
                    raise ValueError("多段线顶点或弧度读取失败") from error
                _n = len(_raw)
                if _n < 2:
                    continue
                # 展开 bulge 弧段为折线（闭合 polyline 段数=顶点数）
                _end = _n if closed else _n - 1
                pts = []
                for _i in range(_end):
                    _p1 = _raw[_i]
                    _p2 = _raw[(_i + 1) % _n] if closed else _raw[_i + 1]
                    _b = float(_p1[2]) if len(_p1) > 2 else 0.0
                    _arc = _bulge_arc_pts(_p1, _p2, _b, n=16)
                    if not pts:
                        pts.extend(_arc)
                    elif len(_arc) >= 2:
                        pts.extend(_arc[1:])
                if len(pts) >= 2:
                    # Mirrored inserts can flip extrusion: these vertices are OCS,
                    # and must be brought back to world coordinates before binding.
                    if t == "LWPOLYLINE" or not e.is_3d_polyline:
                        _elevation = e.dxf.elevation if t == "LWPOLYLINE" else e.dxf.elevation.z
                        pts = [tuple(e.ocs().to_wcs((p[0], p[1], _elevation)))[:2] for p in pts]
                    # ★ 2026-11-19：面积/周长改纯数学（不再为每条多段线建 shapely 对象）
                    area, length = _poly_metrics(pts, bool(closed))
                    raw["polylines"].append({"type": t, "layer": lyr, "layout": _lname,
                                             "points": [list(p) for p in pts],
                                             "closed": closed, "area": area, "length": length,
                                             **_line_meta})
                    # ★ 2026-11-26：闭合多段线同步产轮廓项（与 cad_geometry 重建项同构：
                    #   kind/bbox/width/height/centroid/area/perimeter/texts）。
                    #   下游 cad_frames.detect_frames、cad_ai、cad_dim_anchor 的入参
                    #   prepared["contours"] 由此在 raw 阶段就有值，不再依赖 preprocess。
                    if closed and (area or 0) > 0 and len(pts) >= 3:
                        _pxs = [float(p[0]) for p in pts]
                        _pys = [float(p[1]) for p in pts]
                        _bb = [min(_pxs), min(_pys), max(_pxs), max(_pys)]
                        if _bb[2] > _bb[0] and _bb[3] > _bb[1]:
                            raw["contours"].append({
                                "kind": "closed", "area": float(area),
                                "perimeter": float(length or 0.0), "bbox": _bb,
                                "width": _bb[2] - _bb[0], "height": _bb[3] - _bb[1],
                                "centroid": [sum(_pxs) / len(_pxs), sum(_pys) / len(_pys)],
                                "source_type": "polyline", "layer": lyr,
                                "layout": _lname, "texts": [], "dims": [],
                            })
            elif t in ("TEXT", "MTEXT", "ATTRIB"):
                _raw = e.text if t == "MTEXT" else e.dxf.text
                if t == "MTEXT":
                    # ★ 2026-10-11 修：MTEXT 用 ezdxf 官方 MText.plain_text() 解析纯文本，
                    #   自写正则 clean_mtext 处理不了堆叠文字 {\H0.6x;\S-0.3^-0.6;}（公差上下偏差）、
                    #   字段 %<…>%、%%c/%%d/%%p 控制符、\U+XXXX Unicode 转义（实测 A项目图纸 8 条
                    #   MTEXT 公差被丢）。plain_text() 内置全套格式码解析；clean_mtext 仍作兜底。
                    try:
                        _t = e.plain_text()
                    except Exception:
                        _t = _raw
                else:
                    _t = e.dxf.text
                try:
                    ip = e.dxf.insert
                    if t in ("TEXT", "ATTRIB"):
                        ip = e.ocs().to_wcs(ip)
                    pos = [float(ip.x), float(ip.y)]
                except Exception:
                    pos = None
                # MTEXT 是带格式码的富文本（{\fSimHei|b0|i0|c134|p2;...}），必须清洗，
                # 否则上层拿到的是一串格式垃圾，连"产品规格"四个字都认不出来。
                # ★ 2026-11-16：TEXT 实体也过一遍 Unicode 转义还原 —— 实测图纸
                #   「\U+5168 \U+5B9E \U+6728」既有 MTEXT 也有 TEXT 写法，
                #   只清洗 MTEXT 会漏掉一半（图注/材质说明正是这两类混排）。
                # ★ 2026-11-19：转义还原只做一次（旧版 TEXT 分支先解一次给 lines、
                #   再解一次给 text，同一串正则跑两遍）。
                _dec = decode_unicode_escapes(decode_mif_escapes(_t))
                _lines = (clean_mtext(_dec) if t == "MTEXT" else [_dec])
                txt = "\n".join(_lines) if t == "MTEXT" else _dec
                # ★ 2026-11-20（实测崩溃）：raw 原样串里有孤立代理字符（图纸里
                #   「\pxt2;{\fSimHei…」段落解码出 D800-DFFF 半个代理对），
                #   而 raw 会随 prepared 一起进 AI 载荷/hash/DB → 63MB 处
                #   UnicodeEncodeError 把整条解析打崩。raw 只是留档，删掉代理码位
                #   不改变语义，和 text 走同一把清洗。
                _raw = strip_surrogates(_raw)
                raw["texts"].append({"layer": lyr, "layout": _lname,
                                     "type": t, "text": txt, "lines": _lines,
                                     "raw": _raw,
                                     "pos": pos})
            elif t == "DIMENSION":
                _txt = str(e.dxf.get("text", "") or "")
                def dim_point(key):
                    point = e.dxf.get(key)
                    return [float(point.x), float(point.y)] if point is not None else None
                p1, p1b, p2 = (dim_point(key) for key in ("defpoint", "defpoint2", "defpoint3"))
                try:
                    _tm = e.dxf.text_midpoint
                    _tm = e.ocs().to_wcs(_tm)
                    pos = [float(_tm.x), float(_tm.y)]
                except Exception:
                    pos = list(p1) if p1 else None
                raw["dims"].append({"layer": lyr, "layout": _lname,
                                    "text": _txt,
                                    "type": str(getattr(e.dxf, "dimtype", "") or ""),
                                    # ★ 2026-11-17：标注线角度（DXF 50，单位度）。
                                    #   尺寸链重建必须靠它判投影轴 —— 实测亚振图 1085 个标注里
                                    #   639 个的 defpoint2/defpoint3 与实测值不自洽（如 value=400
                                    #   但两点 dx=400 / dy=317，斜距 510），拿测量点判轴会把 59%
                                    #   的标注误判成"斜标注"排除。角度字段与 value 口径一致，
                                    #   是唯一稳定的判轴依据；缺角度时才退回测量点判定。
                                    "angle": (lambda a: round(float(a), 4) if a is not None else None)(
                                        getattr(e.dxf, "angle", None)),
                                    "pos": pos,
                                    "defpoint": list(p1) if p1 else None,
                                    "defpoint2": list(p1b) if p1b else None,
                                    "defpoint3": list(p2) if p2 else None,
                                    **_line_meta})
                raw["dims"][-1].update(dimension_evidence(e))
                if raw["dims"][-1]["dimension_issues"]:
                    raw["parse_issues"].append({"code": "dimension_conflict",
                        "evidence": _origin, "message": "；".join(raw["dims"][-1]["dimension_issues"])})
            elif t == "LEADER":
                # ★ 引线（LEADER）2026-10-10 新增：件号球标标注的确定性锚点。
                #   机械图装配明细的「序号球标 ①②③…」靠引线指向对应部件视图，
                #   端点序列 = [箭头尖端(指向部件), …折点, 球标端(挨着序号文本)]。
                #   上层用它做「球标序号→明细表行→部件轮廓→规格」三段绑定，
                #   这是比「名字里抠数字」可靠一个量级的规格来源。
                try:
                    _lpts = [[float(v[0]), float(v[1])] for v in (e.vertices or [])]
                except Exception:
                    _lpts = []
                if len(_lpts) >= 2:
                    raw["leaders"].append({"layer": lyr, "layout": _lname,
                                           "points": _lpts, **_line_meta})
            elif t == "HATCH":
                # ★ 2026-12-02：图案填充落成结构化证据（layer / 图案名 / 是否实心 / bbox）。
                #   包围盒不能走 ezdxf.bbox.extents(hatch) —— 实测直接抛
                #   TypeError: 'Hatch' object is not iterable；只能从 path.vertices 与
                #   edge.start/end/center 端点自己算。
                _hx, _hy = [], []
                try:
                    for _hp in e.paths:
                        for _hv in (getattr(_hp, "vertices", None) or []):
                            _hx.append(float(_hv[0]))
                            _hy.append(float(_hv[1]))
                        for _he in (getattr(_hp, "edges", None) or []):
                            for _ha in ("start", "end", "center"):
                                _hv = getattr(_he, _ha, None)
                                if _hv is not None:
                                    _hx.append(float(_hv[0]))
                                    _hy.append(float(_hv[1]))
                except Exception:                            # noqa: BLE001
                    pass
                if _hx and _hy:
                    _hb = [min(_hx), min(_hy), max(_hx), max(_hy)]
                    raw["hatches"].append({
                        "layer": lyr, "layout": _lname,
                        "pattern": str(e.dxf.get("pattern_name") or "").strip(),
                        "solid": bool(int(e.dxf.get("solid_fill", 0) or 0)),
                        "bbox": _hb,
                        "width": _hb[2] - _hb[0], "height": _hb[3] - _hb[1],
                    })
            elif t == "INSERT":
                attribs = {}
                try:
                    for a in e.attribs:
                        attribs[str(a.dxf.tag)] = str(a.dxf.text)
                except Exception:
                    pass
                # ★ 2026-10-19：INSERT 包围盒 —— 文本 BOM 提取（bom_spec_01/02 模式）
                #   需要知道 BOM 表头块的空间范围来定位数据行区域。只对可能是 BOM/图框
                #   的块算 bbox（其余块不算，省时间）；算不出留 None，下游自行退化。
                # ★ 2026-11-03：改用 common.block_extent.insert_bbox —— 走按块名缓存 +
                #   矩阵变换（抽自 frame_render 同构实现，两条路径共享）。
                #   旧版 `_ezbb.extents([e])` 对嵌套块会递归完整展开（实测 RJTT 单条 42s）。
                _bb = None
                try:
                    if re.search(r"(?i)(bom|spec|frame|sheet|图框|明细|标题)", str(e.dxf.name)):
                        from common.block_extent import insert_bbox as _ins_bbox
                        # 缓存挂 doc 上（同一份 doc 内多个 INSERT 共享同一块级 AABB 计算）
                        _cache = getattr(doc, "_block_ext_cache", None)
                        if _cache is None:
                            _cache = {}
                            try:
                                doc._block_ext_cache = _cache
                            except Exception:                  # noqa: BLE001
                                pass                            # 只读 doc 不让挂属性 → 每次新 dict（仍比 extents 快）
                        _bb = _ins_bbox(doc, e, _cache=_cache)
                except Exception:
                    _bb = None
                raw["inserts"].append({"name": str(e.dxf.name), "layer": lyr, "layout": _lname,
                                        "pos": list(e.ocs().to_wcs(e.dxf.insert))[:2],
                                       "rotation": float(getattr(e.dxf, "rotation", 0) or 0),
                                       "attribs": attribs, "bbox": _bb})
            elif t in {"SPLINE", "ELLIPSE", "REGION", "3DSOLID", "BODY", "SURFACE",
                       "ACAD_PROXY_ENTITY", "IMAGE", "PDFUNDERLAY", "DWFUNDERLAY",
                       "DGNUNDERLAY", "OLE2FRAME", "MLEADER", "MULTILEADER", "ACAD_TABLE", "TABLE"}:
                _entry = _unsupported.setdefault(t, {"count": 0, "evidence": _origin})
                _entry["count"] += 1
            if _bucket:
                for _record in raw[_bucket][_before:]:
                    _record.update(_origin)
                    _record["source_layout"] = _origin.get("layout")
                    _record["layout"] = _lname
                    if _template:
                        _record["text_role"] = "titleblock_template"
        except Exception as error:
            raw["parse_issues"].append({"code": "entity_read", "evidence": _origin,
                                        "message": f"{t} 抽取失败：{error}"})
            continue
    print("[cad·计时] read_cad 实体结构化 %.1fs（%d 实体）"
          % (time.time() - _t_ext, len(ents)))
    for _kind, _entry in _unsupported.items():
        raw["parse_issues"].append({"code": "unsupported_entity",
            "message": f"{_kind} 共 {_entry['count']} 个，尚未纳入结构化提取，需核对",
            "entity_type": _kind, **_entry})
    # ★ 2026-11-28（OCS 加载思路）：解析阶段一次遍历就把“有没有 3DSOLID”落成派生事实，
    #   不在 analyze 里为了一个布尔判断重新 readfile 整份 DXF。OCS 的 Document→
    #   DerivedCaches 也是这个口径：文档只解析一次，后续阶段只读缓存/派生索引。
    raw["unsupported_entities"] = {str(k): int(v.get("count") or 0)
                                   for k, v in _unsupported.items()}
    raw["solid3d_count"] = int(raw["unsupported_entities"].get("3DSOLID") or 0)
    raw["has_3d_solids"] = raw["solid3d_count"] > 0
    if _vrects:
        raw["void_rects"] = _CVF.rect_dicts_to_boxes(_vrects)
        raw["void_filtered"] = {"count": len(_vrects), "dropped": _vdropped}
        _pg(16, "① 解析层 · 作废框剔除：斜线框 %d 个，剔除图元 %d 个（%s）"
              % (len(_vrects), sum(_vdropped.values()),
                 " ".join("%s-%d" % (k, v) for k, v in _vdropped.items() if v) or "无"))
    # ★ 2026-10-11 坑①：递归遍历块定义，补全「藏在块里的图层」。
    #   INSERT 只是一个引用（名字/位置/属性），块内部实体不在任何 layout 里，
    #   不递归就拿不全图纸真正用到的图层。这里只补**图层清单**（不并入几何轮廓，
    #   以免污染已验证的轮廓提取/量算结果），并带深度上限防块循环引用。
    # ★ 2026-11-19（read_cad 提速 · 业务必要性判定）：`block_layers` 全仓库**没有任何
    #   消费者**（顶层 layers 已由 doc.layers 给全，块内图层只做展示用且从未被读）。
    #   旧版为它递归遍历全部块定义（深度 6、包含每个块里的每个实体），大图纯属白烧。
    #   默认不扫；确需排查时置 CAD_BLOCK_LAYERS=1 才恢复旧口径。
    raw["block_layers"] = {}
    if str(os.environ.get("CAD_BLOCK_LAYERS") or "").strip() in ("1", "true", "on", "yes"):
        try:
            _bl, _seenblk = {}, set()

            def _walk_block(bname, depth=0):
                if depth > 6 or bname in _seenblk:
                    return
                _seenblk.add(bname)
                try:
                    blk = doc.blocks.get(bname)
                except Exception:
                    return
                if blk is None:
                    return
                for e2 in blk:
                    try:
                        _bl[e2.dxf.layer] = _bl.get(e2.dxf.layer, 0) + 1
                    except Exception:
                        pass
                    try:
                        if e2.dxftype() == "INSERT":
                            _walk_block(e2.dxf.name, depth + 1)
                    except Exception:
                        pass

            for b in doc.blocks:
                _walk_block(b.dxf.name, 0)
            raw["block_layers"] = _bl
        except Exception:
            raw["block_layers"] = {}

    # Instance traversal above already extracts block text exactly once.

    # ★ 2026-11-19（业务必要性）：图纸空间标注映射只对「有 PaperSpace 布局」的图有意义。
    #   单布局（只有 Model）的图，detect_paper_sheets 必然返回空，整段映射是纯开销 ——
    #   直接跳过，结果与旧版一致（两个空 list）。
    try:
        if len(layout_names) > 1:
            from backend.cad_paper_frames import map_paper_annotations as _mpa
            raw["paper_annotations"] = _mpa(doc)
            if raw["paper_annotations"].get("texts") or raw["paper_annotations"].get("leaders"):
                print("[cad·dxf] 图纸空间标注映射到模型坐标：%d 文字 / %d 引线"
                      % (len(raw["paper_annotations"]["texts"]),
                         len(raw["paper_annotations"]["leaders"])))
        else:
            raw["paper_annotations"] = {"texts": [], "leaders": []}
    except Exception as _pae:                            # noqa: BLE001
        raw["paper_annotations"] = {"texts": [], "leaders": []}
        print("[cad·dxf] 图纸空间标注映射异常（不阻断）：%s: %s"
              % (type(_pae).__name__, _pae))

    if tmp and not keep_tmp and os.path.isfile(tmp):
        try:
            os.remove(tmp)
        except BaseException:
            pass
    if return_doc:
        # 把已解析的 doc 顺手带出去，供调用方复用（典型：analyze 里 detect_frames 要再遍历一次）。
        # 不这么做，同一份 24MB 的 DXF 会被 ezdxf.readfile 解析两遍，实测白烧 4.8s。
        # 只在调用方显式要求时才挂，默认不改变任何既有行为。
        raw["_doc"] = doc

    # 单位裁决 + 统一换算（坐标/长度 ×f，面积 ×f²；mm 原生图 factor=1 不动）
    unit_info = _du.resolve_drawing_unit(
        insunits=_insunits, max_dim=_raw_max_dim(raw))
    # ★ 2026-11-14：drawing_units 的候选单位只有 mm/cm/m/inch 四种，量级合理区间
    #   上限 MAX_REAL_MM=50000。**整图被放大 N 倍绘制**的图纸（不是单位错，是绘图
    #   比例）会让四种候选全部出界 → plausible 空 → 退回 factor=1.0，归一机制完全失效。
    #   实测 YD108B：A3 图框绘成 148500×105000（353.57 倍），整图外廓 483524 单位，
    #   四种候选换算后分别是 483 米 / 4.8 公里 / 483 公里 / 12.3 公里，全 >50m 出界。
    #   后果：① 下游尺寸/面积/规格全部放大 353 倍；② 出图页面被撑到 148.5 米，
    #   MuPDF 单帧光栅化 521s 起、正确页面下 >14 分钟。
    #   兜底证据：图框块 bbox ↔ 标准幅面反推比例 k（只在一个都不出界失效时启用）。
    if float(unit_info.get("mm_per_unit") or 1.0) == 1.0:
        _md = _raw_max_dim(raw)
        _fk = _frame_scale_from_doc(doc) if (_md or 0) > 5000.0 else None
        if _fk:
            unit_info["mm_per_unit"] = _fk
            unit_info["policy"] = "frame_ratio_inferred"
            unit_info["frame_scale"] = _fk
            unit_info["suspicious"] = False
            unit_info["converted_max_mm"] = round(_raw_max_dim(raw) * _fk, 3)
            (unit_info.setdefault("reasons", [])).append(
                "量级证据全部出界（外廓 %s 单位 > 四候选上限），改由图框反推绘图比例 "
                "1 单位 = %gmm（换算后外廓 %.1fmm）"
                % (_raw_max_dim(raw), _fk, unit_info["converted_max_mm"]))
    raw["units"] = unit_info
    _factor = float(unit_info["mm_per_unit"])
    _apply_unit_to_raw(raw, _factor)
    # ★ 2026-11-26：把「1 图纸单位 = 多少 mm」挂到 doc 上。出图要跨 Windows spawn
    #   进程边界，子进程拿不到父进程的 doc/raw，只能重新 readfile；没有这个标量，
    #   子进程会把原始 DXF 坐标当 mm 用，而 frames 已经是 mm → 按框裁剪整页落空。
    if return_doc:
        try:
            doc._cad_mm_per_unit = float(_factor)
        except Exception:                        # noqa: BLE001
            pass
    if _factor != 1.0:
        # ★ 几何也一起缩放：出图（biz_frame_render）直接遍历这份 doc 取图元 bbox，
        #   只换算 raw 而 doc 保持 148500mm 原坐标 → 框内 bbox 预处理/页面尺寸/单帧
        #   光栅化成本全按放大后的尺度走（521s），归一等于白做。这里同源缩放，
        #   raw 与 doc 的坐标口径保持一致（raw 是 doc 的抽取结果）。
        if return_doc:
            try:
                from ezdxf.math import Matrix44 as _M44
                _mat = _M44.scale(_factor)
                for _e in list(doc.modelspace()):
                    try:
                        _e.transform(_mat)
                    except Exception:                # noqa: BLE001
                        pass
                doc.header["$INSUNITS"] = 4          # mm
            except Exception as _te:                 # noqa: BLE001
                print("[cad·dxf] 几何单位同步缩放异常（raw 已换算，不阻断）：%s: %s"
                      % (type(_te).__name__, _te))
    raw["parse_complete"] = not raw["parse_issues"]
    return raw


# 标准图纸幅面（mm，长边, 短边）。A0~A4 + 加长 A2/A3/A4 常见档。
_STD_SHEET_WH = ((1189.0, 841.0), (841.0, 594.0), (594.0, 420.0),
                 (420.0, 297.0), (297.0, 210.0), (364.0, 257.0),
                 (257.0, 182.0), (210.0, 148.0))


def _frame_scale_from_doc(doc, max_inserts=4000):
    """按「图框块定义 ↔ 标准幅面」+ INSERT scale 反推绘图比例 k（1 单位 = k mm）。

    为什么不能只看框 bbox 反推幅面：A 系列幅面比例高度相似（都是 1.414），
    148500×105000 同时以 0 误差命中 A0/A2/A3/A4 四档，取哪个都"合理"却给出
    不同的物理尺寸（3872 / 1934 / 1368 / 684mm），无法定位真值。

    精确判据：**块定义**是设计者按真实 mm 画的（未受 INSERT 缩放影响），
    若它精确等于某个标准幅面、而 INSERT 又施加了非 1 的缩放，那么
    「1 / scale」就是被施加的绘图比例。YD108B 实测：
      $CAXA_FRAME_13B17AC1$  块定义 297×210（A4）  xscale=500 → k=0.002
      $CAXA_TITLE_151E506F$  块定义 222×27         xscale=500 → 同上
    换算后整图外廓 483524×0.002 = 967mm（三张 A4 并排），与实物量级吻合。

    判据刻意收紧，任一不满足即放弃（返回 None，调用方保持原口径）：
      · 块定义长宽比/尺寸必须精确命中标准幅面（偏差 ≤2%）—— 自定义图框不猜；
      · x/y 缩放必须一致（非均匀缩放说明是拉伸变形，不可信）；
      · |scale-1| > 5% —— 正常 1:1 插入的图框不触发；
      · 换算后整图外廓必须落在家具合理区间。
    """
    try:
        from ezdxf import bbox as _ezbbox
    except Exception:                                # noqa: BLE001
        return None
    ks = []
    _n_ins = 0
    try:
        for e in doc.modelspace():
            if e.dxftype() != "INSERT":
                continue
            _n_ins += 1
            if _n_ins > max_inserts:
                break
            try:
                sc = float(e.dxf.xscale or 1.0)
                scy = float(e.dxf.yscale or 1.0)
            except Exception:                        # noqa: BLE001
                continue
            if sc <= 0 or abs(sc - scy) > 0.02 * abs(sc):
                continue                             # 非均匀缩放 / 非法 scale
            if abs(sc - 1.0) <= 0.05:
                continue                             # 1:1 插入，正常图纸
            nm = str(e.dxf.name or "")
            try:
                blk = doc.blocks.get(nm)
                bb0 = _ezbbox.extents(blk)
            except Exception:                        # noqa: BLE001
                continue
            if not getattr(bb0, "has_data", False):
                continue
            w0 = float(bb0.extmax.x) - float(bb0.extmin.x)
            h0 = float(bb0.extmax.y) - float(bb0.extmin.y)
            if w0 <= 0 or h0 <= 0:
                continue
            lw, sh0 = (w0, h0) if w0 >= h0 else (h0, w0)
            _hit = any(abs(lw - sw) <= 0.02 * sw and abs(sh0 - sh) <= 0.02 * sh
                       for sw, sh in _STD_SHEET_WH)
            if not _hit:
                continue                             # 块定义不是标准幅面，不猜
            ks.append(1.0 / sc)
    except Exception:                                # noqa: BLE001
        return None
    if not ks:
        return None
    med = sorted(ks)[len(ks) // 2]
    kept = [k for k in ks if abs(k - med) / med <= 0.03]
    return sorted(kept)[len(kept) // 2] if kept else None


def _raw_max_dim(raw):
    """从实际抽取保留的原始坐标点求整体外廓最大跨度（max(x跨, y跨)）。

    作废框/被剔除实体不在 raw 中，故不会被全图游离图元污染；circle 用 center 近似
    （家具图圆多为孔，center 落在板件范围内，不影响整体外廓量级判断）。
    """
    xs, ys = [], []

    def add(q):
        if q is None:
            return
        try:
            xs.append(float(q[0]))
            ys.append(float(q[1]))
        except Exception:
            pass

    for d in raw.get("lines", []):
        add(d.get("start"))
        add(d.get("end"))
    for d in raw.get("circles", []) + raw.get("arcs", []):
        add(d.get("center"))
    for d in raw.get("polylines", []):
        for q in d.get("points", []):
            add(q)
    for d in raw.get("texts", []):
        add(d.get("pos"))
    for d in raw.get("dims", []):
        add(d.get("pos"))
        add(d.get("defpoint"))
    for d in raw.get("inserts", []):
        add(d.get("pos"))
    for d in raw.get("leaders", []):
        for q in d.get("points", []):
            add(q)
    if not xs:
        return None
    return max(max(xs) - min(xs), max(ys) - min(ys))


def _apply_unit_to_raw(raw, factor):
    """把 _ezdxf_raw 产出的全部坐标/长度/面积从原始单位换算到 mm。

    幂次铁律：坐标点、长度、半径 ×f ｜ 面积 ×f² ｜ 角度/旋转不换算。
    paper_pos/paper_points 是图纸空间原始溯源坐标，保持原样。
    """
    def p(pnt):
        return [_du.scale_length(v, factor) for v in pnt] if pnt is not None else None

    def ln(v):
        return _du.scale_length(v, factor) if v is not None else None

    def ar(v):
        return _du.scale_area(v, factor) if v is not None else None

    for d in raw.get("lines", []):
        d["start"], d["end"] = p(d.get("start")), p(d.get("end"))
        d["length"] = ln(d.get("length"))
    for d in raw.get("circles", []):
        d["center"], d["radius"] = p(d.get("center")), ln(d.get("radius"))
        d["length"], d["area"] = ln(d.get("length")), ar(d.get("area"))
    for d in raw.get("arcs", []):
        d["center"], d["radius"] = p(d.get("center")), ln(d.get("radius"))
        d["length"], d["area"] = ln(d.get("length")), ar(d.get("area"))
    for d in raw.get("polylines", []):
        d["points"] = [p(q) for q in d.get("points", [])]
        d["length"], d["area"] = ln(d.get("length")), ar(d.get("area"))
    for d in raw.get("texts", []):
        d["pos"] = p(d.get("pos"))
    for d in raw.get("dims", []):
        d["pos"] = p(d.get("pos"))
        d["defpoint"], d["defpoint2"], d["defpoint3"] = (
            p(d.get("defpoint")), p(d.get("defpoint2")), p(d.get("defpoint3")))
        if d.get("dimension_unit") != "degree":
            for key in ("value", "geom_len", "actual_measurement", "display_value", "text_override_value"):
                if key in d:
                    d[key] = ln(d.get(key))
            d["dimension_unit"] = "mm"
    for d in raw.get("inserts", []):
        d["pos"] = p(d.get("pos"))
        bb = d.get("bbox")
        if bb:
            d["bbox"] = [_du.scale_length(v, factor) for v in bb]
    for d in raw.get("leaders", []):
        d["points"] = [p(q) for q in d.get("points", [])]
    # 作废框描述（仅日志/前端展示）：坐标与宽高同步换算
    for d in raw.get("void_rects", []):
        for k in ("x0", "y0", "x1", "y1", "w", "h"):
            if d.get(k) is not None:
                d[k] = _du.scale_length(d[k], factor)
    # 图纸空间映射结果：pos/points 已是模型坐标需换算；paper_* 原始值不动
    pa = raw.get("paper_annotations") or {}
    for d in pa.get("texts", []):
        d["pos"] = p(d.get("pos"))
    for d in pa.get("leaders", []):
        d["points"] = [p(q) for q in d.get("points", [])]
