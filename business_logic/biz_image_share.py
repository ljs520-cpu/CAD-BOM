# -*- coding: utf-8 -*-
"""订单附图共享转发（订单 BOM 推 ERP 成功后挂接）。

口径（2026-12-01 用户确认）：
  · 触发：订单 BOM 推送 ERP 成功后；转发失败**不阻断**推送结果，只在返回里带提示。
  · 图源：本图解析结果 frames/ 高清帧图（一框一图）；不转 AI 轮廓 / 整图 / 子集目录。
  · 落点：<共享根>/<订单号>/<原图名>；重复触发同名覆盖，不累积历史副本。
  · 配置：common.app_config 的 image_share 段（enabled / path / username / password），
    环境变量 CAD_BOM_IMAGE_SHARE_PATH/USER/PWD/ENABLED 优先级最高；path 留空 = 不启用。

path 三种形态，按前缀自动分流：
  · ftp://host[:port][/root]  —— FTP 上传（被动模式，GBK 目录名）；root 留空 = 登录根目录下直接建订单号子目录。
  · \\\\server\\share\\...     —— Windows SMB 共享复制（配账号时先 net use 建凭据会话）。
  · 本地绝对/相对目录          —— 直接复制。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

_IMG_EXT = (".png", ".jpg", ".jpeg", ".webp")
_ILLEGAL = re.compile(r'[\\/:*?"<>|]')


def _cfg() -> Dict[str, Any]:
    from common import app_config as _a
    return dict(_a.image_share_settings_dict() or {})


def _engine():
    # 与其它 biz 模块同一门面入口，避免双载状态分裂
    from business_logic import biz_bom_pipeline as _bp
    return _bp._engine()


def _safe_name(name: str) -> str:
    """订单号 → 目录名：去掉文件系统非法字符；空值兜底，绝不造出非法路径。"""
    s = _ILLEGAL.sub("_", str(name or "")).strip().strip(". ")
    return s or "未命名订单"


def _frame_images(frames_dir: str) -> List[str]:
    """frames 根目录下的高清帧图；排除元数据/清单、AI 图与预览图。"""
    if not os.path.isdir(frames_dir):
        return []
    out = []
    for fn in sorted(os.listdir(frames_dir)):
        if fn.startswith("_"):
            continue
        low = fn.lower()
        if not low.endswith(_IMG_EXT):
            continue
        if low.endswith(("_ai.png", ".ai.jpg", "_preview.png")):
            continue
        out.append(fn)
    return out


def _resolve_frames_dir(key: str) -> str:
    """按键变体找存在且有帧图的 frames 目录（与预览收集同口径，兼容 _lrdwg 等后缀目录）。"""
    eng = _engine()
    variants = getattr(eng, "key_variants", lambda _k: [_k])(key) or [key]
    for st in variants:
        d = os.path.join(eng.cad_img_dir_for(st), "frames")
        if _frame_images(d):
            return d
    # 都没图也回退默认目录，交给上层判空
    return os.path.join(eng.cad_img_dir_for(key), "frames")


# ---------------- FTP 通道（标准库 ftplib，无第三方依赖） ----------------

def _ftp_target(path: str) -> Optional[Tuple[str, int, str]]:
    """解析 ftp://host[:port][/root]；非 ftp 形态返回 None。"""
    u = urlsplit(str(path or ""))
    if u.scheme.lower() != "ftp" or not u.hostname:
        return None
    return u.hostname, u.port or 21, (u.path or "").strip("/")


def _ftp_ensure_dir(ftp, rel_dir: str) -> None:
    """逐级确保相对目录存在（不存在则 MKDIR），并 CWD 进该目录。"""
    for part in [p for p in rel_dir.split("/") if p]:
        try:
            ftp.cwd(part)
        except Exception:  # noqa: BLE001 —— 目录不存在就建，其它异常交上层
            ftp.mkd(part)
            ftp.cwd(part)


def _ftp_push(frames_dir: str, frames: List[str], host: str, port: int,
              root: str, order: str, user: str, pwd: str) -> Tuple[int, List[str], str]:
    """上传帧图到 FTP <root>/<订单号>/；同名 STOR 覆盖。返回 (copied, failures, target)。"""
    from ftplib import FTP

    ftp = FTP()
    try:
        ftp.connect(host, port, timeout=20)
        ftp.login(str(user or ""), str(pwd or ""))
        ftp.set_pasv(True)
        ftp.encoding = "gbk"  # 现场 FTP 目录名走 GBK，避免中文列目录解码报错

        rel = "/".join(x for x in (root, _safe_name(order)) if x)
        _ftp_ensure_dir(ftp, rel)

        copied, failures = 0, []
        for fn in frames:
            src = os.path.join(frames_dir, fn)
            try:
                with open(src, "rb") as fh:
                    ftp.storbinary("STOR " + fn, fh)
                copied += 1
            except Exception as e:  # noqa: BLE001 —— 单张失败不影响其余帧
                failures.append("%s: %s" % (fn, type(e).__name__))
        target = "ftp://%s%s/%s" % (host, (":%d" % port if port != 21 else ""), rel)
        return copied, failures, target
    finally:
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            ftp.close()


# ---------------- SMB / 本地目录复制通道 ----------------

def _is_unc(path: str) -> bool:
    return str(path or "").replace("/", "\\").startswith("\\\\")


def _share_host(path: str) -> str:
    """UNC 路径取到共享根（\\\\server\\share）；net use 只连到这一层。"""
    parts = [x for x in str(path).replace("/", "\\").split("\\") if x]
    return "\\\\" + "\\".join(parts[:2]) if len(parts) >= 2 else ""


def _ensure_session(path: str, user: str, pwd: str) -> None:
    """UNC 共享且配了账号时，先建立/刷新 Windows 凭据会话；本机/已映射目录跳过。"""
    if not (_is_unc(path) and str(user or "").strip()):
        return
    host = _share_host(path)
    if not host:
        return
    subprocess.run(
        ["net", "use", host, str(pwd or ""), "/user:" + str(user).strip()],
        check=False, capture_output=True, text=True,
    )


def _fs_push(frames_dir: str, frames: List[str], path: str, order: str,
             user: str, pwd: str) -> Tuple[int, List[str], str]:
    """本地/SMB 复制到 <path>/<订单号>/；同名 copy2 覆盖。"""
    _ensure_session(path, user, pwd)
    dst_dir = os.path.join(path, _safe_name(order))
    os.makedirs(dst_dir, exist_ok=True)
    copied, failures = 0, []
    for fn in frames:
        src = os.path.join(frames_dir, fn)
        dst = os.path.join(dst_dir, fn)
        try:
            if os.path.abspath(src) != os.path.abspath(dst):
                shutil.copy2(src, dst)
            copied += 1
        except Exception as e:  # noqa: BLE001
            failures.append("%s: %s" % (fn, type(e).__name__))
    return copied, failures, dst_dir


def sync_order_images(key: str, order_no: Any = None) -> Dict[str, Any]:
    """把本图帧图转发到共享目录的订单号子目录。全程不抛异常（失败不阻断 BOM 推送）。"""
    order = str(order_no or "").strip()
    cfg = _cfg()
    path = str(cfg.get("path") or "").strip()

    from common import app_config as _a
    if not _a.api_section_enabled("image_share"):
        return {"ok": True, "skipped": "image_share 已禁用", "copied": 0}
    if not path:
        return {"ok": True, "skipped": "image_share 共享路径未配置", "copied": 0}
    if not order:
        return {"ok": True, "skipped": "无订单号，未转发附图", "copied": 0}

    try:
        frames_dir = _resolve_frames_dir(key)
        frames = _frame_images(frames_dir)
        if not frames:
            return {"ok": True, "skipped": "本图无帧图", "copied": 0, "source": frames_dir}

        user, pwd = str(cfg.get("username") or ""), str(cfg.get("password") or "")
        ftp_t = _ftp_target(path)
        if ftp_t:
            copied, failures, target = _ftp_push(
                frames_dir, frames, ftp_t[0], ftp_t[1], ftp_t[2], order, user, pwd)
        else:
            copied, failures, target = _fs_push(
                frames_dir, frames, path, order, user, pwd)

        if failures:
            return {"ok": False, "copied": copied, "target_dir": target,
                    "msg": "部分附图转发失败：" + "；".join(failures[:5])}
        return {"ok": True, "copied": copied, "target_dir": target,
                "msg": "已转发 %d 张附图 → %s" % (copied, target)}
    except Exception as e:  # noqa: BLE001 —— 转发异常绝不回传给 BOM 推送主流程
        return {"ok": False, "copied": 0,
                "msg": "附图转发异常：%s: %s" % (type(e).__name__, e)}
