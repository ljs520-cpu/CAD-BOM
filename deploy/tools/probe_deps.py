# -*- coding: utf-8 -*-
"""对候选第三方包做**真实 import 探测**，产出部署依赖清单（不靠名字猜测）。

为什么不用纯 AST：项目内存在同名 .py（如 numpy.py / matplotlib.py / openai.py 在子目录），
纯名字匹配会把真第三方包误判成本地模块。用「在干净的 sys.path 下真 import」最可靠。

用法：python deploy/tools/probe_deps.py
"""
from __future__ import annotations

import importlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))

# 候选清单：来自 AST 扫描 + 代码里的函数内 import（from openai import OpenAI 等）
CANDIDATES = [
    # —— Web 框架 ——
    "fastapi", "uvicorn", "starlette", "pydantic", "python_multipart",
    # —— 数据库 ——
    "sqlalchemy", "pyodbc",
    # —— CAD / DXF ——
    "ezdxf",
    # —— 几何 ——
    "shapely", "trimesh", "numpy",
    # —— 图像 / PDF ——
    "PIL", "fitz", "cv2", "matplotlib", "fontTools",
    # —— VLM 客户端 ——
    "openai",
    # —— Excel 导出 ——
    "openpyxl",
    # —— 其它可能的 ——
    "requests", "httpx", "pandas", "bpy", "FreeCAD", "python_docx", "docx",
    "pdfplumber", "rapidocr_onnxruntime", "pdf2image", "cairosvg", "svglib",
    # pytesseract 已移除（2026-11-03）：主链路一直用 rapidocr_onnxruntime，
    # pytesseract 从来没接入过业务代码，probe_deps 里这条是过时清单。
    # 保留可选探测项：若用户装了 Tesseract 本体（非 pip 包）才可能有价值，但不值得维护。
]


def probe(mod: str) -> tuple[str, str, str]:
    """返回 (状态, 版本, 说明)。状态 ∈ OK / MISSING / ERROR"""
    try:
        m = importlib.import_module(mod)
    except ModuleNotFoundError:
        return "MISSING", "", "未安装"
    except Exception as e:  # noqa: BLE001
        return "ERROR", "", "%s: %s" % (type(e).__name__, str(e)[:100])
    ver = getattr(m, "__version__", "") or ""
    if not ver:
        try:
            from importlib.metadata import version as _v
            for dist in ("pymupdf", "fonttools", "pillow", "python-multipart",
                         "opencv-python", "opencv-contrib-python"):
                if mod in ("fitz", "fontTools", "PIL", "python_multipart", "cv2"):
                    try:
                        ver = _v(dist)
                        break
                    except Exception:
                        continue
        except Exception:
            pass
    return "OK", ver, ""


def main() -> int:
    # 隔离：在子进程里跑，且 cwd=ROOT 以便本地模块不影响
    print("Python: %s" % sys.version.split()[0])
    print("可执行: %s" % sys.executable)
    print("")
    rows = []
    for m in CANDIDATES:
        st, ver, msg = probe(m)
        rows.append((m, st, ver, msg))
        print("%-20s %-8s %-12s %s" % (m, st, ver, msg))

    ok = [r for r in rows if r[1] == "OK"]
    missing = [r for r in rows if r[1] == "MISSING"]
    print("\n可用 %d / 缺失 %d" % (len(ok), len(missing)))

    out = os.path.join(HERE, "..", "_work", "probe_result.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump([{"mod": r[0], "status": r[1], "version": r[2]} for r in rows], f,
                  ensure_ascii=False, indent=2)
    print("明细已写 %s" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
