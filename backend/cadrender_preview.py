"""图纸检查的 cadrender 快速总览。

为什么单独一层：
  · 检查阶段的目的是**尽快把风险摆到前面**，不是在这一步等 32 个图框逐个
    走「DXF 矢量回放 → PDF → 光栅裁切」。旧链路首检实测可达 60s 级，
    用户看到的是“检查很卡”，风险反而被拖到最后。
  · cadrender 是 Rust 实现的 DWG/DXF 直读渲染器，读原图 + 渲染一张纸面
    总览通常 0.1~1s；中文图签用系统 CJK 字体替换后仍可读。
  · 这里只产出**检查总览**，不写 `dwg_img/frames`，不碰解析阶段的高清图缓存；
    详细图框仍由原链路在用户点「进入 AI 解析」后生成，避免低清检查图污染
    VLM 喂图缓存。

口径：
  · 优先渲染原图已有的 paper-space 布局（DWG 直接读，不先转 DXF）；
  · 没有可用布局（空布局/只有空白页）时，生成一个仅用于预览的临时 DXF，
    用 viewport 把模型空间整体框进一页；
  · 结果按源文件 mtime/size + 渲染宽度缓存，重复检查直接命中；
  · cadrender 不可用 / 打不开时返回 ok=False，由调用方决定是否回退旧链路，
    本模块绝不抛异常打断体检。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from io import BytesIO
from pathlib import Path

from common.cad_region_images import atomic_write as _atomic_write

from common.cad_render_mono import render_white_paper

_CACHE_VERSION = "cadrender-check-overview-3"
_MAX_SHEETS = 6          # 检查总览只需要少量纸面页，避免异常文件几十个布局拖时间
_MAX_W = 2048            # 与旧检查预览同宽；细节留给解析阶段


def _font_path() -> str:
    """选一个能显示中文的 TTF。cadrender 的 font= 只接受 .ttf 路径。"""
    env = str(os.environ.get("CADRENDER_FONT") or "").strip()
    if env and os.path.isfile(env):
        return env
    for p in (
        r"C:\Windows\Fonts\AlibabaPuHuiTi-2-55-Regular.ttf",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\ARIALUNI.TTF",
    ):
        if os.path.isfile(p):
            return p
    return ""


def _png_info(data: bytes):
    """返回 (width, height, 是否空白, sha256)；坏图当空白。"""
    try:
        from PIL import Image
        im = Image.open(BytesIO(data)).convert("L")
        lo, hi = im.getextrema()
        return im.width, im.height, (hi - lo < 8), hashlib.sha256(data).hexdigest()
    except Exception:                                     # noqa: BLE001
        return 0, 0, True, hashlib.sha256(data).hexdigest()


def _source_sig(path: str, max_w: int) -> str:
    st = os.stat(path)
    raw = "%s|%s|%s|%s|%s" % (
        os.path.abspath(path), st.st_size, st.st_mtime_ns, int(max_w),
        _CACHE_VERSION,
    )
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()


def _read_manifest(cache_dir: Path, sig: str):
    try:
        with open(cache_dir / "manifest.json", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("sig") != sig:
            return None
        files = data.get("images") or []
        if not files or any(not os.path.isfile(str(x.get("file") or "")) for x in files):
            return None
        data["cache_hit"] = True
        return data
    except (OSError, ValueError, TypeError):
        return None


def _save_manifest(cache_dir: Path, sig: str, data: dict) -> None:
    try:
        payload = dict(data)
        payload["sig"] = sig
        _atomic_write(
            str(cache_dir / "manifest.json"),
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    except OSError:
        pass


def _render_options() -> dict:
    # 2026-12-01：ACI7 白线在白底上会整片消失（BTT1174 货架实测）；
    # 统一走 common.cad_render_mono，白底+黑底双 pass 合成白纸黑线。
    return {
        "format": "png",
        "color": "mono",
        "full_detail": True,
        "preset": "preview",
    }


def _record_from_png(data: bytes, path: Path, index: int, sheet: str, ms: int):
    w, h, blank, sha = _png_info(data)
    if blank or not w or not h:
        return None
    _atomic_write(str(path), data)
    return {
        "index": index,
        "file": str(path),
        "w": w,
        "h": h,
        "name": sheet or os.path.basename(path),
        "sheet": sheet,
        "drawing_no": "",
        "ms": int(ms),
    }


def _open_direct(path: str, font: str):
    import cadrender
    if str(path).lower().endswith(".dxf"):
        from backend import cadrender_native as _crn
        return _crn.open_fixed(path, font)
    try:
        return cadrender.open(path, font=font or None)
    except Exception:
        # DWG 因版本/编码打不开时，退回项目已有的 LibreDWG→DXF（通常已缓存）。
        from backend.cad_dxf import resolve_dxf
        dxf = resolve_dxf(path)
        if not dxf:
            raise
        from backend import cadrender_native as _crn
        return _crn.open_fixed(dxf, font)


def _render_original_layouts(path: str, out_dir: Path, max_w: int,
                              font: str) -> tuple[list[dict], list[str], dict]:
    """渲染原图 paper-space 布局；返回 (records, log, info)。"""
    t0 = time.perf_counter()
    doc = _open_direct(path, font)
    log = ["[cadrender] 直读 %s：parse=%sms sheets=%s" % (
        os.path.basename(path), (doc.info or {}).get("parse_ms"), doc.sheets)]
    records, seen = [], set()
    for idx, sheet in enumerate(list(doc.sheets or [])[:_MAX_SHEETS]):
        try:
            t = time.perf_counter()
            data = render_white_paper(doc, sheet, int(max_w), **_render_options())
            ms = int((time.perf_counter() - t) * 1000)
            sha = hashlib.sha256(data).hexdigest()
            if sha in seen:
                continue
            rec = _record_from_png(data, out_dir / ("overview_%02d.png" % (idx + 1)),
                                   idx, sheet, ms)
            if rec:
                seen.add(sha)
                records.append(rec)
        except Exception as exc:                           # noqa: BLE001
            log.append("[cadrender] 布局 %s 渲染跳过：%s: %s"
                       % (sheet, type(exc).__name__, str(exc)[:80]))
    log.append("[cadrender] 原布局总览 %d 张，%.0fms"
               % (len(records), (time.perf_counter() - t0) * 1000))
    return records, log, {"mode": "layout", "sheets": list(doc.sheets or [])}


def _bbox_of_frames(frames):
    boxes = []
    for f in frames or []:
        try:
            boxes.append((float(f["x0"]), float(f["y0"]), float(f["x1"]), float(f["y1"])))
        except (KeyError, TypeError, ValueError):
            continue
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _mm_per_unit(units: int) -> float:
    # DXF $INSUNITS: 1=inch, 2=feet, 4=mm, 5=cm, 6=m；未知按 mm。
    return {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}.get(int(units or 4), 1.0)


def _render_model_overview(path: str, out_dir: Path, max_w: int,
                           font: str, frames=None) -> tuple[list[dict], list[str], dict]:
    """没有可用 paper 布局时，生成一个只用于总览的临时 DXF。

    注意：这是**整模型一页**，不是逐图框。逐图框的尺寸文字在临时 viewport
    下会按模型注释比例放大，不能拿来当解析图；这里只服务“先看全局风险”。
    性能口径：直接改一份临时 readfile 的新 doc，不再用 Importer 复制 1000+
    块定义（J3577 实测 24s → 6s）；该 doc 不进入 read_cad 的共享缓存。
    """
    import ezdxf
    from backend.cad_dxf import resolve_dxf

    t0 = time.perf_counter()
    dxf = Path(path) if str(path).lower().endswith(".dxf") else Path(resolve_dxf(path) or "")
    if not dxf.is_file():
        raise RuntimeError("DWG 转 DXF 失败，无法生成总览")
    doc = ezdxf.readfile(str(dxf))
    # ezdxf 1.4.4 在 MATERIALS 表含字符串条目时 saveas 会 AttributeError；
    # 总览只需要几何，清空材质表最稳（不影响线条/文字）。
    try:
        doc.materials.clear()
    except Exception:                                      # noqa: BLE001
        pass
    # 模型总览同样会碰到 MULTILEADER 内联 SimSun：先修字再保存临时 DXF。
    try:
        from frontend.biz_frame_render import _fix_dxf_text_fonts
        _fix_dxf_text_fonts(doc)
    except Exception:                                      # noqa: BLE001
        pass
    bbox = _bbox_of_frames(frames)
    if bbox is None:
        from ezdxf import bbox as _bbox
        ext = _bbox.extents(doc.modelspace())
        if not ext.has_data:
            raise RuntimeError("模型空间没有可渲染内容")
        bbox = (ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y)
    x0, y0, x1, y1 = bbox
    w, h = max(x1 - x0, 1e-6), max(y1 - y0, 1e-6)
    pad = max(w, h) * 0.02
    w, h = w + pad * 2, h + pad * 2

    units = int(getattr(doc, "units", 0) or 4)
    mm_per_unit = _mm_per_unit(units)
    page_w, page_h = w * mm_per_unit, h * mm_per_unit
    lay = doc.layouts.new("CHECK_OVERVIEW")
    lay.page_setup(size=(page_w, page_h), margins=(0, 0, 0, 0), units="mm")
    vp = lay.add_viewport(
        center=(page_w / 2, page_h / 2), size=(page_w, page_h),
        view_center_point=(x0 + (x1 - x0) / 2, y0 + (y1 - y0) / 2, 0),
        view_height=h,
    )
    vp.dxf.status = 1

    tmp = tempfile.NamedTemporaryFile(suffix=".dxf", delete=False)
    tmp.close()
    try:
        doc.saveas(tmp.name)
        import cadrender
        cdoc = cadrender.open(tmp.name, font=font or None)
        t = time.perf_counter()
        data = render_white_paper(cdoc, "CHECK_OVERVIEW", int(max_w), **_render_options())
        ms = int((time.perf_counter() - t) * 1000)
        rec = _record_from_png(data, out_dir / "overview_01.png", 0,
                               "模型总览", ms)
        log = ["[cadrender] 无可用 paper 布局 → 模型总览；建临时 DXF=%.0fms，渲染=%dms"
               % ((time.perf_counter() - t0) * 1000, ms)]
        return ([rec] if rec else []), log, {"mode": "model"}
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass


def render_overview(path: str, out_dir: str, max_w: int = _MAX_W,
                    frames=None, force: bool = False) -> dict:
    """生成检查总览；永不抛异常，调用方按 ok/ error 决定回退。"""
    t0 = time.perf_counter()
    path = str(path or "").strip()
    out_dir = Path(str(out_dir or "")).resolve()
    result = {"ok": False, "images": [], "kind": "", "mode": "", "cache_hit": False,
              "log": [], "error": "", "elapsed_ms": 0}
    if not path or not os.path.isfile(path):
        result["error"] = "源文件不存在"
        return result
    try:
        sig = _source_sig(path, max_w)
        cache_dir = out_dir / sig[:16]
        if not force:
            hit = _read_manifest(cache_dir, sig)
            if hit:
                result.update(hit)
                result["ok"] = bool(result.get("images"))
                result["cache_hit"] = True
                result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
                return result
        cache_dir.mkdir(parents=True, exist_ok=True)
        font = _font_path()
        records, log, info = _render_original_layouts(path, cache_dir, max_w, font)
        if not records:
            # 模型总览要临时写一份全图 DXF；23MB 级图纸在 Windows 上可能 20s+，
            # 与“检查先出风险”冲突。大图默认不在检查阶段硬造，逐图框留给解析阶段。
            max_model_mb = float(os.environ.get("CAD_CHECK_MODEL_OVERVIEW_MAX_MB") or "3")
            size_mb = os.path.getsize(path) / (1024.0 * 1024.0)
            if size_mb > max_model_mb:
                log.append("[cadrender] 源图 %.1fMB > %.1fMB，跳过模型总览（可在解析阶段出逐图框）"
                           % (size_mb, max_model_mb))
                info = {"mode": "model_skipped"}
            else:
                log.append("[cadrender] 原布局为空/全空白 → 回退模型总览")
                records2, log2, info2 = _render_model_overview(
                    path, cache_dir, max_w, font, frames=frames)
                records.extend(records2)
                log.extend(log2)
                if records:
                    info = info2
        for i, rec in enumerate(records):
            rec["index"] = i
        if not records and info.get("mode") == "model_skipped":
            result.update({
                "ok": False, "images": [], "kind": "cadrender_overview",
                "mode": "model_skipped", "log": log,
                "error": "模型总览已跳过：源图较大，逐图框将在解析阶段生成",
                "cache_hit": False,
            })
            result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
            return result
        result.update({
            "ok": bool(records),
            "images": records,
            "kind": "cadrender_overview",
            "mode": info.get("mode") or "",
            "log": log,
            "error": "" if records else "cadrender 未生成可读总览",
            "cache_hit": False,
        })
        if records:
            _save_manifest(cache_dir, sig, {
                "ok": True, "images": records, "kind": result["kind"],
                "mode": result["mode"], "log": log, "elapsed_ms": 0,
            })
    except Exception as exc:                               # noqa: BLE001
        result["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:160])
        result["log"].append("[cadrender] 快速总览失败：" + result["error"])
    result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
    return result


__all__ = ["render_overview", "_MAX_W"]
