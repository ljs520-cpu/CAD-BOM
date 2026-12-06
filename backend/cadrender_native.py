# -*- coding: utf-8 -*-
"""生产图框渲染：cadrender 原生 PNG（TTF + 内置 SHX 笔画字体）。

主线仍是 ``cadrender`` 直接出 PNG；2026-12-01 起 ``cadrender-core`` 接入了
内置 Hershey SHX 面（romans/simplex/txt/isocp 等标准样式），纯拉丁 SHX 样式
按 CAD 单线体渲染；带 bigfont 或实际含中文的样式继续走 ``ARIALUNI`` TTF，
避免中文丢字。整份 DXF 只读一次、audit 一次、保存一次；每框在同一个
``cadrender.Document`` 上直接渲染 PNG，不再生成 SVG、不再启动 Edge/Chrome。
纯纸面图框（图例/标题栏/说明）把该布局纸面实体整页复制进模型空间一次，
再用 VIEWPORT 定位到图框 bbox。

输出字段与旧 `render_frames` 保持兼容：
``index/file/w/h/name/drawing_no/cadToPixel/bounds/dpi/sha256/reused``。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

_BACKEND_VERSION = "cadrender-native-v8"
_MAX_WORKERS = 4


def available() -> bool:
    try:
        import cadrender  # noqa: F401
        import ezdxf  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _font_path() -> str:
    env = str(os.environ.get("CADRENDER_FONT") or "").strip()
    if env and os.path.isfile(env):
        return env
    for p in (
        r"C:\Windows\Fonts\ARIALUNI.TTF",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\AlibabaPuHuiTi-2-55-Regular.ttf",
    ):
        if os.path.isfile(p):
            return p
    return ""


def open_fixed(path: str, font: Optional[str] = None):
    """读取 DXF 后修中文字体，再交给 cadrender。

    修复必须落在**临时副本**上：源 DXF 是解析/缓存的事实，不能被渲染改掉。
    cadrender 打开时一次性读完，临时文件可以立即删除。
    """
    import cadrender
    import ezdxf

    doc = ezdxf.readfile(str(path))
    try:
        doc.materials.clear()             # ezdxf 1.4.4 材质表字符串条目会导致 saveas 失败
    except Exception:                     # noqa: BLE001
        pass
    from frontend.biz_frame_render import _fix_dxf_text_fonts
    _fix_dxf_text_fonts(doc)

    fd, tmp = tempfile.mkstemp(suffix=".dxf")
    os.close(fd)
    try:
        doc.saveas(tmp, encoding="utf-8")
        return cadrender.open(tmp, font=font or None)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _safe_stem(name: str) -> str:
    keep = "-_.() "
    out = "".join(c for c in str(name or "") if c.isalnum() or c in keep)
    return (out or "frame")[:80]


def _bbox(fr: Any) -> Optional[Tuple[float, float, float, float]]:
    if isinstance(fr, dict):
        try:
            x0, y0 = float(fr["x0"]), float(fr["y0"])
            x1, y1 = float(fr["x1"]), float(fr["y1"])
            if x1 > x0 and y1 > y0:
                return x0, y0, x1, y1
        except (KeyError, TypeError, ValueError):
            pass
        b = fr.get("bbox") or []
        if len(b) >= 4:
            try:
                x0, y0, x1, y1 = [float(v) for v in b[:4]]
                if x1 > x0 and y1 > y0:
                    return x0, y0, x1, y1
            except (TypeError, ValueError):
                return None
    elif isinstance(fr, (list, tuple)) and len(fr) >= 4:
        try:
            x0, y0, x1, y1 = [float(v) for v in fr[:4]]
            if x1 > x0 and y1 > y0:
                return x0, y0, x1, y1
        except (TypeError, ValueError):
            return None
    return None


def _frame_seed(dxf_path: str, b: Tuple[float, float, float, float], layout: str,
                max_w: int) -> str:
    st = os.stat(dxf_path)
    raw = json.dumps([os.path.abspath(dxf_path), st.st_size, st.st_mtime_ns,
                      list(b), layout, int(max_w), _BACKEND_VERSION],
                     sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _sig_of(seed: str, max_w: int) -> str:
    return "%s|%s|w=%d" % (_BACKEND_VERSION, seed, int(max_w))


def _load_sig(fp: str, sig_load: Optional[Callable]) -> str:
    if callable(sig_load):
        try:
            return str(sig_load(fp) or "")
        except Exception:  # noqa: BLE001
            return ""
    try:
        return str((json.loads(Path(fp + ".vcrop.json").read_text(encoding="utf-8")) or {}).get("sig") or "")
    except Exception:  # noqa: BLE001
        return ""


def _save_sig(fp: str, sig: str, sig_save: Optional[Callable]) -> None:
    if callable(sig_save):
        try:
            sig_save(fp, sig)
            return
        except Exception:  # noqa: BLE001
            return
    try:
        Path(fp + ".vcrop.json").write_text(
            json.dumps({"sig": sig}, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _drop_sig(fp: str, sig_del: Optional[Callable]) -> None:
    if callable(sig_del):
        try:
            sig_del(fp)
            return
        except Exception:  # noqa: BLE001
            return
    try:
        os.remove(fp + ".vcrop.json")
    except OSError:
        pass


def _write_atomic(path: str, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _paper_view(doc, layout: str, b: Tuple[float, float, float, float], ctx=None):
    """纸面图框 → (view_center_x, view_center_y, view_height, is_paper, has_viewport)。

    纸面图框的 bbox 是布局页坐标，不能直接塞给模型空间 viewport。
    找到包含图框中心的源 VIEWPORT，按它的「图框高度 / 模型视高」比例
    把纸面偏移换算成模型偏移；找不到 VIEWPORT 的是纯纸面内容（标题栏、
    图例、说明），由调用方复制纸面实体并按 bbox 建 VIEWPORT 直接渲染。

    ctx = (extents, viewports) 由调用方按布局缓存，避免每框重算全布局 bbox。
    """
    x0, y0, x1, y1 = b
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    if not layout or layout == "Model":
        return (cx, cy, y1 - y0, False, True)
    try:
        if ctx is None:
            lay = doc.layouts.get(layout)
            if lay is None:
                return (cx, cy, y1 - y0, False, True)
            from ezdxf import bbox as _bbox
            ext = _bbox.extents(list(lay), fast=True)
            vps = [v for v in lay.query("VIEWPORT") if int(getattr(v.dxf, "status", 0) or 0) > 0]
        else:
            ext, vps = ctx
        if ext is None or not ext.has_data:
            return (cx, cy, y1 - y0, False, True)
        ex0, ey0 = ext.extmin.x, ext.extmin.y
        ex1, ey1 = ext.extmax.x, ext.extmax.y
        tol = max(abs(ex1 - ex0), abs(ey1 - ey0)) * .03
        if not (ex0 - tol <= cx <= ex1 + tol and ey0 - tol <= cy <= ey1 + tol):
            return (cx, cy, y1 - y0, False, True)
        cand = [v for v in vps
                if abs(v.dxf.center.x - cx) <= v.dxf.width / 2.0
                and abs(v.dxf.center.y - cy) <= v.dxf.height / 2.0]
        if not cand:
            # 图框中心在纸面范围内，但不在任何 VIEWPORT 内：纯纸面文字/图例。
            return (cx, cy, y1 - y0, True, False)
        v = min(cand, key=lambda z: float(z.dxf.width) * float(z.dxf.height))
        vh = float(v.dxf.height)
        if vh <= 0 or float(v.dxf.view_height) <= 0:
            return (cx, cy, y1 - y0, True, False)
        ratio = float(v.dxf.view_height) / vh
        vcx = float(v.dxf.view_center_point.x) + (cx - float(v.dxf.center.x)) * ratio
        vcy = float(v.dxf.view_center_point.y) + (cy - float(v.dxf.center.y)) * ratio
        return (vcx, vcy, (y1 - y0) * ratio, True, True)
    except Exception:  # noqa: BLE001
        return (cx, cy, y1 - y0, False, True)


def _layout_ctx(doc, layout: str):
    if not layout or layout == "Model":
        return None
    try:
        lay = doc.layouts.get(layout)
        if lay is None:
            return None
        from ezdxf import bbox as _bbox
        ext = _bbox.extents(list(lay), fast=True)
        vps = [v for v in lay.query("VIEWPORT") if int(getattr(v.dxf, "status", 0) or 0) > 0]
        return (ext, vps)
    except Exception:  # noqa: BLE001
        return None


def _copy_paper_to_model(doc, layout: str) -> int:
    """把某纸面布局的全部纸面实体复制进模型空间一次。

    纯纸面图框（图例/说明/标题栏）没有 VIEWPORT。旧做法是每个框都把整页
    956 个实体重新复制进独立布局再存盘，4 个图例框要 4 次 copy+save，
    实测 80s+。这里只复制一次，之后每个纸面框用 VIEWPORT 定位到对应
    bbox，渲染 0.01s/框。
    """
    if not layout or layout == "Model":
        return 0
    try:
        lay = doc.layouts.get(layout)
        if lay is None:
            return 0
        ms = doc.modelspace()
        copied = 0
        for e in list(lay):
            if e.dxftype() in ("VIEWPORT", "OLE2FRAME"):
                continue
            try:
                ms.add_entity(e.copy())
                copied += 1
            except Exception:  # noqa: BLE001
                continue
        return copied
    except Exception:  # noqa: BLE001
        return 0


def _explode_frame_blocks(doc, items, log) -> int:
    """炸开与目标图框相交的顶层 INSERT。

    BTT1174 实测：货架是一个 2744 实体的块参照 *U1589，插入点在
    (16094,-6736)，旋转 225°，真实几何落在页 1（-7951..-4428,
    15243..17698）内。cadrender 按 INSERT 插入点裁剪/渲染时整块丢失，
    PNG 里只剩标题栏和尺寸线 —— 用户看到的就是「截取没有货架」。
    这里只炸开与目标框相交、且没有 ATTRIB 的块（标题栏属性块保持原样），
    把块几何落到模型空间后再交给 cadrender。
    """
    try:
        from ezdxf import bbox as _bbox
    except Exception:                                    # noqa: BLE001
        return 0
    boxes = [tuple(it["bbox"]) for it in items if it.get("bbox")]
    if not boxes:
        return 0
    msp = doc.modelspace()
    done = 0
    for ins in list(msp.query("INSERT")):
        try:
            if list(getattr(ins, "attribs", []) or []):
                continue                                  # 标题栏属性块不炸，保留文字
            ents = list(ins.virtual_entities())
            if not ents:
                continue
            ext = _bbox.extents(ents)
            if not ext.has_data:
                continue
            x0, y0, x1, y1 = ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y
            if not any(x0 <= bx1 and x1 >= bx0 and y0 <= by1 and y1 >= by0
                       for bx0, by0, bx1, by1 in boxes):
                continue
            msp.delete_entity(ins)
            for ent in ents:
                msp.add_entity(ent)
            done += 1
        except Exception:                                # noqa: BLE001
            continue
    if done:
        log.append("[cad] 目标框内块参照已展开 %d 个（避免 INSERT 裁剪丢货架/柜体）" % done)
    return done


def render_frames(dxf_path: str, frames: Sequence[Any], out_dir: str, log=None,
                  names: Optional[Sequence[str]] = None,
                  frame_nos: Optional[Sequence[str]] = None,
                  idx_off: int = 0, idx_map: Optional[Sequence[int]] = None,
                  limit: Optional[int] = None, max_w: int = 4096,
                  px_cap: Optional[int] = None,
                  progress_cb: Optional[Callable] = None,
                  cancel_cb: Optional[Callable] = None,
                  t0: Optional[float] = None,
                  sig_load: Optional[Callable] = None,
                  sig_save: Optional[Callable] = None,
                  sig_del: Optional[Callable] = None,
                  safe_no: Optional[Callable] = None,
                  doc=None, **_kwargs) -> List[Dict[str, Any]]:
    """按图框渲染；返回 old render_frames 兼容记录。失败返回 []。"""
    log = log if log is not None else []
    t_all = float(t0) if t0 else time.time()
    if not available():
        log.append("[cad] cadrender-native 依赖缺失（cadrender/ezdxf）")
        return []
    if not dxf_path or not os.path.isfile(dxf_path) or not frames:
        return []
    try:
        import cadrender
        import ezdxf
        from PIL import Image
        from common.cad_render_mono import render_white_paper
    except Exception as e:  # noqa: BLE001
        log.append("[cad] cadrender-native 导入失败：%s: %s" % (type(e).__name__, str(e)[:80]))
        return []

    width = max(320, int(px_cap or max_w or 4096))
    width = min(width, int(max_w or 4096), 8192)
    # 4096 在 SJ 酒店这类高密 hatch 图上单框要 15s；默认 2400 兼顾标题栏可读性和速度，
    # 需要更高清时显式设 CADRENDER_FRAME_MAX_W=4096。
    _native_cap = int(os.environ.get("CADRENDER_FRAME_MAX_W") or 2400)
    width = max(320, min(width, _native_cap))
    os.makedirs(out_dir, exist_ok=True)
    records: List[Dict[str, Any]] = []
    items: List[Dict[str, Any]] = []
    for i, fr in enumerate(frames):
        b = _bbox(fr)
        if not b:
            continue
        gi = int(idx_map[i]) if idx_map and i < len(idx_map) else i + int(idx_off or 0)
        nm = str(names[gi]) if names and gi < len(names) else "frame_%02d.png" % gi
        no = safe_no(frame_nos[gi]) if (callable(safe_no) and frame_nos and gi < len(frame_nos)) else (
            str(frame_nos[gi]) if frame_nos and gi < len(frame_nos) else "")
        items.append({"i": i, "gi": gi, "bbox": b, "name": nm, "no": no,
                      "layout": str(fr.get("layout") or "Model")})
    if not items:
        return []
    if limit and int(limit) > 0:
        items = items[:int(limit)]
    # 全命中时不要重新 read/audit/save 整份 DXF（SJ 酒店一次要 3~5s）。
    if sig_load:
        try:
            from PIL import Image
            cached = []
            for it in items:
                x0, y0, x1, y1 = it["bbox"]
                w, h = x1 - x0, y1 - y0
                wpx = min(width, 800) if (w < 150 or h < 200) else width
                seed = _frame_seed(dxf_path, it["bbox"], it["layout"], wpx)
                fp = os.path.join(out_dir, "%s_%s.png" % (_safe_stem(Path(it["name"]).stem), seed))
                sig = _sig_of(seed, wpx)
                if not (os.path.isfile(fp) and _load_sig(fp, sig_load) == sig):
                    break
                with Image.open(fp) as im:
                    pw, ph = im.size
                mp = json.loads(Path(fp + ".map.json").read_text(encoding="utf-8"))
                sha = hashlib.sha256(Path(fp).read_bytes()).hexdigest()
                if not (pw and ph and mp.get("sha256") == sha):
                    break
                cached.append({"index": it["gi"], "file": fp, "w": pw, "h": ph,
                               "name": it["name"], "drawing_no": it["no"],
                               "cadToPixel": mp.get("cadToPixel"),
                               "bounds": mp.get("bounds"), "dpi": mp.get("dpi", 300),
                               "sha256": sha, "reused": True,
                               "warnings": mp.get("warnings", []),
                               "requestedBounds": mp.get("requestedBounds")})
            if len(cached) == len(items):
                cached.sort(key=lambda r: int(r.get("index") or 0))
                log.append("[cad] 出图后端=cadrender-native（%s）：%d/%d 框全部命中缓存，0.0s"
                           % (_BACKEND_VERSION, len(cached), len(items)))
                return cached
        except Exception:  # noqa: BLE001
            pass
    if callable(cancel_cb):
        try:
            cancel_cb()
        except InterruptedError:
            raise
        except Exception:  # noqa: BLE001
            pass

    tmp_dir = tempfile.mkdtemp(prefix="cadrender_native_")
    tmp_dxf = os.path.join(tmp_dir, "frames.dxf")
    try:
        doc = ezdxf.readfile(dxf_path)
        t_stage = time.perf_counter()
        t_read = time.perf_counter()
        auditor = doc.audit()
        t_audit = time.perf_counter()
        fixes = len(auditor.fixes or [])
        if auditor.errors:
            log.append("[cad] cadrender-native audit 仍有 %d error（继续）" % len(auditor.errors))
        # R2018 文件仍可能带 ANSI_936 代码页；统一按 UTF-8 保存，cadrender 读中文才不会乱码。
        try:
            doc.encoding = "utf-8"
        except Exception:  # noqa: BLE001
            pass
        t_text = time.perf_counter()
        layout_ctx = {}
        for it in items:
            lay = it["layout"]
            if lay not in layout_ctx:
                layout_ctx[lay] = _layout_ctx(doc, lay)
        layout_name = {}
        paper_master = {}
        for n, it in enumerate(items):
            x0, y0, x1, y1 = it["bbox"]
            w, h = x1 - x0, y1 - y0
            vx, vy, vh, is_paper, has_vp = _paper_view(
                doc, it["layout"], it["bbox"], ctx=layout_ctx.get(it["layout"]))
            it["wpx"] = min(width, 800) if (w < 150 or h < 200) else width
            it["n"] = n
            it["paper_only"] = bool(is_paper and not has_vp)
            it["paper"] = is_paper
            it["has_vp"] = has_vp
            it["copied"] = 0
            name = "CR%03d" % n
            it["sheet"] = name
            try:
                lo = doc.layouts.new(name)
            except Exception:  # noqa: BLE001
                lo = doc.layout(name)
            lo.page_setup(size=(w, h), margins=(0, 0, 0, 0), units="mm")
            if it["paper_only"]:
                # 纯纸面图框：整页纸面实体只往模型空间复制一次，之后所有纸面框
                # 共用同一份实体、用 VIEWPORT 定位到 bbox（0.01s/框）。
                lay_key = it["layout"]
                if lay_key not in paper_master:
                    paper_master[lay_key] = _copy_paper_to_model(doc, lay_key)
                it["copied"] = paper_master[lay_key]
                lo.add_viewport(center=(w / 2.0, h / 2.0), size=(w, h),
                                view_center_point=((x0 + x1) / 2.0, (y0 + y1) / 2.0),
                                view_height=max(h, 1e-6))
            elif has_vp or not is_paper:
                lo.add_viewport(center=(w / 2.0, h / 2.0), size=(w, h),
                                view_center_point=(vx, vy), view_height=max(vh, 1e-6))
            layout_name[name] = it
        # ★ 2026-12-01 用户实报「生成图纸咋还是乱码」：
        #   这张 BTT1174 的明细表单元格是 AutoCAD MIF 多字节写法
        #   （`{\F...;\M+2A457\M+2ABCA...}`），cadrender 只认 UTF-8，会把 `\M+`
        #   当普通字符吃掉，图上剩「2A457+2ABC...」一串叠字。原生出图路径
        #   之前直接 ezdxf.readfile → saveas，没走旧渲染管线的 _fix_dxf_text_fonts，
        #   所以 2026-11-30 的 MIF 解码没生效。这里在保存前复用同一套解码 + 中文字体修复。
        try:
            from frontend.biz_frame_render import _fix_dxf_text_fonts
            _fix_dxf_text_fonts(doc)
            log.append("[cad] MIF/Unicode 文本解码 + 中文字体修复完成")
        except Exception as _e:                                    # noqa: BLE001
            log.append("[cad] MIF/Unicode 文本解码失败（继续出图）：%s: %s"
                       % (type(_e).__name__, str(_e)[:160]))
        _explode_frame_blocks(doc, items, log)
        doc.saveas(tmp_dxf, encoding="utf-8")
        t_save = time.perf_counter()
        cd = cadrender.open(tmp_dxf, font=_font_path() or None)
        t_open = time.perf_counter()
        log.append("[cad] cadrender-native 准备：read=%.2fs audit=%.2fs text=%.2fs "
                   "save=%.2fs open=%.2fs"
                   % (t_read - t_stage, t_audit - t_read, t_text - t_audit,
                      t_save - t_text, t_open - t_save))
        sheets = list(cd.sheets or [])
        # cadrender 的 sheet 名可能按布局顺序回显；按名字找不到时用尾部顺序。
        base_sheets = max(0, len(sheets) - len(items))

        def _one(it):
            x0, y0, x1, y1 = it["bbox"]
            wpx = int(it.get("wpx") or width)
            fp_seed = _frame_seed(dxf_path, it["bbox"], it["layout"], wpx)
            fp = os.path.join(out_dir, "%s_%s.png" % (_safe_stem(Path(it["name"]).stem), fp_seed))
            it["file"] = fp
            sig = _sig_of(fp_seed, wpx)
            if os.path.isfile(fp) and _load_sig(fp, sig_load) == sig:
                try:
                    with Image.open(fp) as im:
                        w, h = im.size
                    mp = json.loads(Path(fp + ".map.json").read_text(encoding="utf-8"))
                    sha = hashlib.sha256(Path(fp).read_bytes()).hexdigest()
                    if w and h and mp.get("sha256") == sha:
                        return {"index": it["gi"], "file": fp, "w": w, "h": h,
                                "name": it["name"], "drawing_no": it["no"],
                                "cadToPixel": mp.get("cadToPixel"),
                                "bounds": mp.get("bounds"), "dpi": mp.get("dpi", 300),
                                "sha256": sha, "reused": True,
                                "warnings": mp.get("warnings", []),
                                "requestedBounds": mp.get("requestedBounds")}
                except Exception:  # noqa: BLE001
                    pass
            try:
                sheet = it["sheet"] if it["sheet"] in sheets else (
                    sheets[base_sheets + int(it["n"])] if base_sheets + int(it["n"]) < len(sheets) else it["sheet"])
                t_png = time.perf_counter()
                png = render_white_paper(
                    cd, sheet, wpx, format="png", color="mono",
                    full_detail=True, preset="preview", frame="paper")
                t_png = time.perf_counter() - t_png
                with Image.open(io.BytesIO(png)) as im:
                    w, h = im.size
                _write_atomic(fp, png)
                sha = hashlib.sha256(png).hexdigest()
                sx, sy = w / (x1 - x0), h / (y1 - y0)
                cad_to_pixel = [sx, 0, 0, -sy, -x0 * sx, y1 * sy]
                font_name = os.path.basename(_font_path() or "") or "builtin"
                mp = {"cadToPixel": cad_to_pixel,
                      "bounds": [x0, y0, x1, y1],
                      "requestedBounds": [x0, y0, x1, y1],
                      "dpi": 300, "sha256": sha,
                      "warnings": ["cadrender 原生出图（%s）；字体=%s；纸面实体=%d"
                                   % (_BACKEND_VERSION, font_name, int(it.get("copied") or 0))]}
                _write_atomic(fp + ".map.json", json.dumps(mp, ensure_ascii=False).encode("utf-8"))
                _save_sig(fp, sig, sig_save)
                log.append("[cad] %s png=%.2fs size=%dx%d"
                           % (it["name"], 0.0, w, h))
                return {"index": it["gi"], "file": fp, "w": w, "h": h,
                        "name": it["name"], "drawing_no": it["no"],
                        "cadToPixel": cad_to_pixel, "bounds": [x0, y0, x1, y1],
                        "dpi": 300, "sha256": sha, "warnings": mp["warnings"],
                        "requestedBounds": [x0, y0, x1, y1]}
            except Exception as e:  # noqa: BLE001
                log.append("[cad] %s 原生出图失败：%s: %s"
                           % (it["name"], type(e).__name__, str(e)[:100]))
                _drop_sig(fp, sig_del)
                return None

        workers = min(_MAX_WORKERS, max(1, len(items)))
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_one, it): it for it in items}
            for fut in as_completed(futs):
                if callable(cancel_cb):
                    try:
                        cancel_cb()
                    except InterruptedError:
                        raise
                    except Exception:  # noqa: BLE001
                        pass
                rec = None
                try:
                    rec = fut.result()
                except Exception as e:  # noqa: BLE001
                    log.append("[cad] cadrender-native 线程失败：%s: %s" % (type(e).__name__, str(e)[:80]))
                if rec:
                    records.append(rec)
                done += 1
                if callable(progress_cb):
                    try:
                        progress_cb(done, "cadrender 原生出图 · %d/%d" % (done, len(items)))
                    except Exception:  # noqa: BLE001
                        pass
        records.sort(key=lambda r: int(r.get("index") or 0))
        log.append("[cad] 出图后端=cadrender-native（%s）：%d/%d 框，%.1fs，audit fixes=%d"
                   % (_BACKEND_VERSION, len(records), len(items), time.time() - t_all, fixes))
        return records
    except Exception as e:  # noqa: BLE001
        log.append("[cad] cadrender-native 整体失败：%s: %s" % (type(e).__name__, str(e)[:120]))
        return []
    finally:
        try:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
