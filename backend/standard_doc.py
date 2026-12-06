# -*- coding: utf-8 -*-
"""第①步「预览规范」的 PDF 产物管理。

Word 是规则书的源文件，页面只在线预览 PDF。这里负责：
1. 源 Word 不变且 PDF 已存在时直接复用；
2. Word 更新或 PDF 缺失时，用本机 Word 转一次 PDF（临时文件 + 原子替换），
   避免多进程读到半个文件。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

DOCX_NAME = "CAD图纸规范体检规则_20261125_V1.0.docx"
PDF_NAME = "CAD图纸规范体检规则_20261125_V1.0.pdf"

_LOCK = threading.Lock()


def paths(root: str | os.PathLike[str]) -> tuple[Path, Path]:
    """返回 (Word 源文件, PDF 预览文件)。"""
    base = Path(root)
    return base / DOCX_NAME, base / PDF_NAME


def ensure_pdf(root: str | os.PathLike[str]) -> Path:
    """确保 PDF 比 Word 新；需要时调用本机 Word 转换。

    转换失败但已有旧 PDF 时继续返回旧 PDF，保证页面至少可预览；
    两者都不存在时抛出 FileNotFoundError，由路由翻译成 404。
    """
    docx_path, pdf_path = paths(root)
    # PDF 才是预览产物：源 Word 只是重建时的输入。Word 被移走/清理时，
    # 已生成的 PDF 照常提供，不能把「没有 Word」等同于「没有规范」。
    if pdf_path.is_file() and (not docx_path.is_file()
                               or pdf_path.stat().st_mtime >= docx_path.stat().st_mtime):
        return pdf_path

    if not docx_path.is_file():
        raise FileNotFoundError(
            f"规范 PDF 与 Word 源文件都不存在：{pdf_path.name} / {docx_path.name}")

    with _LOCK:
        if pdf_path.is_file() and pdf_path.stat().st_mtime >= docx_path.stat().st_mtime:
            return pdf_path

        tmp_path = pdf_path.with_name(pdf_path.name + ".tmp.pdf")
        try:
            _word_to_pdf(docx_path, tmp_path)
            if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
                raise RuntimeError("Word 转 PDF 未生成有效文件")
            os.replace(tmp_path, pdf_path)
            return pdf_path
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _word_to_pdf(docx_path: Path, pdf_path: Path) -> None:
    """调用本机 Microsoft Word 导出 PDF（仅 Windows 桌面环境）。"""
    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:  # pragma: no cover - 仅非 Windows 环境触发
        raise RuntimeError("当前环境未安装 pywin32，无法把规范 Word 转成 PDF") from exc

    pythoncom.CoInitialize()
    word = None
    doc = None
    try:
        # DispatchEx：不复用用户正在编辑的 Word 实例，避免弹窗或文档锁。
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        doc = word.Documents.Open(str(docx_path), ReadOnly=True, Visible=False)
        doc.SaveAs2(str(pdf_path), 17)  # 17 = wdFormatPDF
        # Word 偶发在 Close 阶段报 RPC 不可用，但文件已经落盘；以文件为准。
        for _ in range(10):
            if pdf_path.is_file() and pdf_path.stat().st_size > 0:
                break
            time.sleep(0.2)
    finally:
        for closer in (
            lambda: doc.Close(0) if doc is not None else None,
            lambda: word.Quit() if word is not None else None,
        ):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass
        pythoncom.CoUninitialize()
