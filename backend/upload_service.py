# -*- coding: utf-8 -*-
"""文件上传服务：图纸上传、落盘、DWG预热。

从 web_api.py 提取出来，减少主文件体积。
"""
import logging
import ntpath
import os
import re
import posixpath
import shutil
import tempfile
import threading

from fastapi import HTTPException

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_ALLOWED_EXTENSIONS = {
    ".dwg", ".dxf", ".pdf",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp",
}
_WINDOWS_RESERVED_RE = re.compile(
    r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)
_WINDOWS_INVALID_CHARS = frozenset('<>:"/\\|?*')
_log = logging.getLogger("cad_bom.upload")

# 派生图纸/中间产物：不能当作「原始图纸」参与重新解析（否则会拿 _lrdwg.dxf 覆盖 DWG 的结果）
_DERIVED_MARKS = ("_lrdwg", "解析结果", "_preview", "_thumb", "_frames", "_tiles")
_DRAWING_EXT_RANK = {".dwg": 0, ".dxf": 1, ".pdf": 2,
                     ".png": 3, ".jpg": 3, ".jpeg": 3, ".webp": 3, ".bmp": 3}


def is_derived_file(name):
    """文件名是否属于解析中间产物（不是用户上传的原图）。"""
    n = os.path.basename(str(name or "")).lower()
    if not n or n.startswith(".") or n.endswith(".part") or n.endswith(".link"):
        return True
    return any(mark in n for mark in _DERIVED_MARKS)


def ensure_source_copy(path, key=""):
    """把原始图纸固化到 upload_dir，供「重新解析」永远能找回同一份文件。

    服务器部署口径：浏览器上传本来就落在 upload_dir，直接复用（0 IO）。
    从文件夹/历史路径进来的图（可能在别的盘）才复制一次：
      · 同卷优先 os.link 硬链接（不占额外空间、几乎不耗时）
      · 跨卷才 copy2 到临时文件再原子替换；目标已存在且大小一致则直接复用
    失败返回原路径，解析照常进行，只是记录里保留原路径。
    """
    p = str(path or "").strip()
    if not p or not os.path.isfile(p):
        return p
    try:
        from common.app_config import upload_dir as _upload_dir
        root = os.path.realpath(_upload_dir())
        os.makedirs(root, exist_ok=True)
        rp = os.path.realpath(p)
        # 已在 upload_dir 且不是派生文件 → 就是稳定副本
        if os.path.dirname(rp) == root and not is_derived_file(os.path.basename(rp)):
            return p
        # 派生文件（如 _lrdwg.dxf）：同 key 的原图还在 upload_dir 就用原图
        if is_derived_file(os.path.basename(rp)):
            for fn in os.listdir(root):
                fp = os.path.join(root, fn)
                if os.path.isfile(fp) and not is_derived_file(fn) \
                        and os.path.splitext(fn)[0] == str(key or "").strip():
                    return fp
        dest = os.path.join(root, os.path.basename(rp))
        # 已有同名副本：大小一致且不比源旧 → 直接复用（重解析零 IO）
        try:
            if os.path.isfile(dest) and os.path.getsize(dest) == os.path.getsize(rp) \
                    and os.path.getmtime(dest) >= os.path.getmtime(rp) - 1:
                return dest
        except OSError:
            pass
        # 同卷：硬链接到临时名再原子替换（不占空间，也不会让解析线程看到半份文件）
        _link_tmp = dest + ".link"
        try:
            if os.path.exists(_link_tmp):
                os.remove(_link_tmp)
            os.link(rp, _link_tmp)
            os.replace(_link_tmp, dest)
            return dest
        except OSError:
            try:
                os.remove(_link_tmp)
            except OSError:
                pass
        # 跨卷：仅此一次复制
        tmp = dest + ".part"
        try:
            shutil.copy2(rp, tmp)
            os.replace(tmp, dest)
            return dest
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            _log.warning("原始图纸固化失败，沿用原路径 path=%r", p, exc_info=True)
            return p
    except Exception:                              # noqa: BLE001
        _log.warning("原始图纸固化异常，沿用原路径 path=%r", p, exc_info=True)
        return p



def _audit_failure(op_log, name, message, error_msg):
    if not op_log:
        return
    try:
        op_log("upload", "drawing", name, message,
               success=False, error_msg=error_msg)
    except Exception:                                        # noqa: BLE001
        _log.warning("上传失败审计写入失败 name=%r", name, exc_info=True)


def _clean_filename(raw_name):
    """只保留文件名本体；拒绝空名、NUL、控制字符和非法扩展名。"""
    raw = str(raw_name or "").strip()
    if not raw:
        raise HTTPException(400, "文件名不能为空")
    if "\x00" in raw:
        raise HTTPException(400, "文件名包含非法字符")
    name = ntpath.basename(posixpath.basename(raw))
    if not name or name in (".", ".."):
        raise HTTPException(400, "文件名不能为空")
    if any(ord(ch) < 32 for ch in name):
        raise HTTPException(400, "文件名包含非法字符")
    if any(ch in _WINDOWS_INVALID_CHARS for ch in name):
        raise HTTPException(400, "文件名包含非法字符")
    if _WINDOWS_RESERVED_RE.match(name):
        raise HTTPException(400, "文件名不能使用 Windows 保留设备名")
    if len(name) > 255:
        raise HTTPException(400, "文件名过长")
    ext = os.path.splitext(name)[1].lower()
    if ext not in _ALLOWED_EXTENSIONS:
        raise HTTPException(400, "仅支持 DWG、DXF、PDF 及 PNG、JPG、WEBP、BMP 图片")
    return name


async def save_upload_file(file, upload_dir, op_log=None):
    """流式上传文件落盘。

    - 文件名净化（basename 防目录穿越）与扩展名白名单
    - 声明大小先于读取拒绝；读取时按 1MB 分块累计，超过 50MB 立即停止
    - 同目录临时文件 + os.replace 原子替换，异常时清理临时文件
    - DWG 后台预热转换；预热或线程启动失败写 warning 日志
    """
    name = _clean_filename(getattr(file, "filename", None))

    # ★ 2026-12-03（不允许同时操作）：同 key 正在解析时拒绝上传覆盖原图。
    #   上传是 os.replace 原子替换，若解析线程正在读同一路径，轻则读不到、重则读到半份新图。
    try:
        from backend.task_manager import _FILE_LOCKS, _TASKS, _lock_key
        _tid = _FILE_LOCKS.get(_lock_key(name))
        if _tid and _TASKS.get(_tid, {}).get("running"):
            raise HTTPException(409, "该图纸正在解析，请等本轮结束后再上传")
    except HTTPException:
        raise
    except Exception:                                        # noqa: BLE001
        pass

    expected_size = getattr(file, "size", None)
    try:
        expected = int(expected_size) if expected_size is not None else None
    except (TypeError, ValueError, OverflowError):
        expected = None
    if expected is not None and expected > MAX_UPLOAD_BYTES:
        _audit_failure(op_log, name, "上传文件过大", "超过50MB限制")
        raise HTTPException(400, "文件超过 50 MB")

    root = os.path.realpath(os.path.abspath(str(upload_dir)))
    os.makedirs(root, exist_ok=True)
    target = os.path.join(root, name)
    tmp_path = None
    committed = False
    total = 0
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".upload-", suffix=".part", dir=root)
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    _audit_failure(op_log, name, "上传文件过大", "超过50MB限制")
                    raise HTTPException(400, "文件超过 50 MB")
                out.write(chunk)
        os.replace(tmp_path, target)
        committed = True
    except HTTPException:
        raise
    except Exception as exc:                                 # noqa: BLE001
        _log.warning("上传文件落盘失败 name=%r", name, exc_info=True)
        raise HTTPException(500, "文件保存失败") from exc
    finally:
        if tmp_path and not committed:
            try:
                os.remove(tmp_path)
            except FileNotFoundError:
                pass
            except OSError:
                _log.warning("上传临时文件清理失败 path=%r", tmp_path, exc_info=True)

    # DWG 后台预热 DXF 转换
    if target.lower().endswith(".dwg"):
        def _prewarm_dxf():
            try:
                from business_logic import frame_quick_scan as _fq
                _fq.prewarm(target)
            except Exception:                                # noqa: BLE001
                _log.warning("DWG 预热失败 path=%r", target, exc_info=True)

        try:
            threading.Thread(target=_prewarm_dxf, daemon=True,
                             name="dwg-prewarm").start()
        except Exception:                                    # noqa: BLE001
            _log.warning("DWG 预热线程启动失败 path=%r", target, exc_info=True)

    if op_log:
        try:
            op_log("upload", "drawing", name,
                   f"上传图纸（{total//1024}KB）", success=True)
        except Exception:                                    # noqa: BLE001
            _log.warning("上传成功审计写入失败 name=%r", name, exc_info=True)
    return {"name": name, "path": target, "size_kb": round(total / 1024, 1)}
