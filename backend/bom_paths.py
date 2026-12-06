# -*- coding: utf-8 -*-
"""bom_paths —— 解析键 / 结果目录 / 输出路径安全（leaf-ish，仅依赖 CONFIG）。

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import os
import re
import time

from backend.bom_config import (
    CONFIG,
)

# DWG→DXF 中间转换产物名后缀（LibreDWG/_lrdwg、ODA/_oda、其它/_conv）。
# 解析落库/落盘可能沿用中间件名（带此后缀），而前台记录键是去后缀的原始名，
# 读写两侧必须双向互认，否则新产物按后缀键落盘后按原始名读取会对不上。
_CONV_SUFFIXES = ("_lrdwg", "_oda", "_conv")
_CONV_SUFFIX_RE = re.compile(r"_(?:lrdwg|oda|conv)$", re.I)


def _cfg_result_root():
    """解析结果根目录：读配置（config_app.json → storage.result_root）。

    2026-10-20：CONFIG 缺键时的兜底不再写字面量盘符；配置本身不可读时
    才回落到项目根下的「解析结果」，保证任何情况下都能给出一个确定目录。"""
    try:
        from common.app_config import result_root as _rr
        return _rr()
    except Exception:                                        # noqa: BLE001 —— 配置异常回落
        return _os.path.normpath(_os.path.join(_ROOT, "解析结果"))


def parse_key_of(pdf_path):
    """识别键 = PDF 文件名（不含扩展名）。改了图纸内容想重算，用 force=True 强制重新解析。"""
    return os.path.splitext(os.path.basename(str(pdf_path)))[0].strip()
def key_variants(k):
    """同一图纸的多种键形式：带/不带扩展名互认，转换后缀双向互认。

    上传文件名是「A项目图纸.dwg」，而解析落库键可能是「A项目图纸」（parse_key_of 去扩展名）；
    LibreDWG/ODA 转换还会产出「A项目图纸_lrdwg.dxf」，落库/落盘可能沿用带后缀的中间件名。
    load/list/读图时把「带/不带扩展名」「带/不带 _lrdwg/_oda/_conv 后缀」都试一遍，避免
    「后缀键存、原始名取」对不上，也兜住同图多条脏记录。"""
    if not k:
        return [k]
    raw = str(k)
    base, ext = os.path.splitext(raw)
    stems = {base} if ext else {raw}
    for b in list(stems):
        stripped = _CONV_SUFFIX_RE.sub("", b)
        if stripped and stripped != b:
            stems.add(stripped)
    for c in list(stems):
        for suf in _CONV_SUFFIXES:
            stems.add(c + suf)
    variants = []
    for s in stems:
        variants.append(s)
        if ext:
            variants.append(s + ext)
        else:
            for e in (".dwg", ".dxf", ".pdf"):
                variants.append(s + e)
    seen, out = set(), []
    for v in variants:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out
def _better_record(a, b):
    """列表去重时挑更好的记录：updated_at **新者优先**（强制重新解析后界面必须看到新的）；
    同刻则部件多者优先，再同则带扩展名者优先（上传原名更权威）。"""
    if str(a[3] or "") != str(b[3] or ""):
        return str(a[3] or "") > str(b[3] or "")
    if a[1] != b[1]:
        return a[1] > b[1]
    return bool(os.path.splitext(a[0])[1]) and not bool(os.path.splitext(b[0])[1])
def resolve_result_dir(stem):
    """按上传文件名派生解析结果目录：<result_root>/<stem>解析结果。

    一律按上传文件名派生（<stem>解析结果），不同图纸互不串档；
    result_dir_map 保留为可选逃生口（默认空：不再复用旧命名，避免文件名与目录对不上）。
    ★ 2026-10-20：root 的来源为 CONFIG['result_root']（由 config_app.json 决定），
      下面的兜底也走配置函数，不再写字面量 —— 换存储盘只改配置，不改代码。"""
    root = CONFIG.get("result_root") or _cfg_result_root()
    mp = CONFIG.get("result_dir_map", {}) or {}
    if stem in mp:
        cand = norm_path(os.path.join(root, mp[stem]))
        if os.path.isdir(cand):
            return cand
    return norm_path(os.path.join(root, stem + "解析结果"))
def norm_path(p):
    """统一路径分隔符为 '/'，避免 'D:/目录\\文件.xlsx' 这种正斜杠反斜杠混写。

    Windows 下 / 与 \\ 都能用（os.path.join 在 Windows 上产出 \\，于是和用户手写的
    'D:/...' 拼在一起就混了），统一成正斜杠只为**日志/报错更好读**，不影响功能。"""
    return os.path.abspath(p).replace("\\", "/")
def _is_locked(path):
    """目标文件是否正被别的进程独占（Excel / WPS 打开时会锁住，写入就 PermissionError）。"""
    if not os.path.exists(path):
        return False
    try:
        with open(path, "r+b"):
            return False
    except (PermissionError, OSError):
        return True
def safe_output_path(out):
    """挑一个能写的输出路径：目标被占用就自动加时间戳另存，不让整条流程中断。

    最常见的占用源 = Excel/WPS 正开着上一次导出的同名文件（你的 PermissionError
    十有八九就是它）。另存而不是报错，避免「关一下 Excel 再重跑」的往返。"""
    path = norm_path(out)
    if not _is_locked(path):
        return path
    stem, ext = os.path.splitext(path)
    ts = time.strftime("%H%M%S")
    for i in range(1, 100):
        alt = f"{stem}_{ts}" + (f"({i})" if i > 1 else "") + ext
        if not _is_locked(alt):
            print(f"[提示] 原文件正被占用（多半是 Excel/WPS 正开着）：{os.path.basename(path)}")
            print(f"       已自动另存为：{os.path.basename(alt)}")
            return alt
    return path
