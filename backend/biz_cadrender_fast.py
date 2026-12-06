# -*- coding: utf-8 -*-
"""cadrender 快扫：体检开场 0.1s 内读出图名/图号/文字层（替换慢速文字读取）。

为什么只替换「文字读取」而不是整个出图
--------------------------------------
实测（BTT1174，2.38MB DWG）：
  · `cadrender.open()`          **0.08s**（当前 read_cad 1.8~3.3s）
  · `doc.texts("Model")`        **0.003s / 1780 条**
  · `doc.render("Model", ...)`  → `SheetNotFoundError`：cadrender 文档明确写
    “Model space is not a sheet”，只能渲染 paper-space layout tabs。
    本项目图纸内容全在模型空间，出图统一由 `backend/cadrender_native.py`
    复制纸面实体 + VIEWPORT 定位到图框 bbox 后渲染，不再走 ezdxf/PyMuPDF 矢量裁图。

这里只把体检开场最需要的「图名 / 图号 / 文字层」用 cadrender 提前读出来，
让第一步快检在出图之前就能给出结论；正式体检（几何/线型/标注判据）仍走
`biz_drawing_preflight`，本模块的字段只作**预估值**（estimated=True）。

中文：cadrender 把 GBK 字节按 latin-1 暴露，需 `encode('latin-1').decode('gbk')`
还原（实测「日期 / 比例 / 重量 / 組立尺寸:2118x985x1586mm」）。

降级：cadrender 未安装 / 打开失败 / GDK 图纸走 DXF → 返回 ok=False，调用方照旧。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List

_log = logging.getLogger(__name__)


def available() -> bool:
    try:
        import cadrender                        # noqa: F401
        return True
    except Exception:                           # noqa: BLE001
        return False


def _fix_gbk(s: Any) -> str:
    """cadrender 暴露的 GBK 字节串按 latin-1 解码 → 还原中文。"""
    if not isinstance(s, str):
        return ""
    try:
        fixed = s.encode("latin-1").decode("gbk")
        return fixed if fixed else s
    except (UnicodeError, AttributeError):
        return s


def fast_scan(path: str) -> Dict[str, Any]:
    """快速扫描 DWG/DXF 的模型空间文字，提取图名 / 图号候选 + 图层统计。

    返回 `ok=False` 表示不可用（不抛异常，调用方无感降级）。
    `fields` 的口径直接复用 `biz_drawing_preflight._fields_from_lines`，
    不另写一套图名/图号判据 —— 避免快检与正式体检互相矛盾。
    """
    path = str(path or "").strip()
    if not path or not os.path.isfile(path):
        return {"ok": False, "reason": "文件不存在"}
    try:
        import cadrender
    except Exception as e:                      # noqa: BLE001
        return {"ok": False, "reason": "cadrender 不可用：%s" % type(e).__name__}

    try:
        doc = cadrender.open(path)
    except Exception as e:                      # noqa: BLE001
        _log.warning("cadrender 打开失败（回退原链路）：%s: %s",
                     type(e).__name__, e, exc_info=True)
        return {"ok": False, "reason": "%s: %s" % (type(e).__name__, str(e)[:160])}

    try:
        try:
            texts = doc.texts("Model") or []
        except Exception:                       # noqa: BLE001
            # 没有模型空间文字（纯布局图）→ 全 sheet 读一次
            texts = doc.texts(None) or []
        lines: List[str] = []
        layers = set()
        for t in texts:
            if not isinstance(t, dict):
                continue
            lines.append(_fix_gbk(t.get("text") or ""))
            if t.get("layer"):
                layers.add(str(t["layer"]))
        fields: Dict[str, str] = {}
        if lines:
            try:
                from business_logic.biz_drawing_preflight import _fields_from_lines
                got = _fields_from_lines(lines) or {}
                # ezdxf 侧的 `_fields_from_lines` 返回 (fields, labels_seen) 二元组，
                # 这里只要 fields；直接 .items() 会把 tuple 当 dict 用而崩。
                if isinstance(got, tuple):
                    got = got[0] if got and isinstance(got[0], dict) else {}
                fields = {k: str((v or {}).get("value") or "").strip()
                          for k, v in got.items() if isinstance(v, dict)}
            except Exception as e:              # noqa: BLE001
                _log.warning("cadrender 图名/图号提取失败（只回统计）：%s: %s",
                             type(e).__name__, e, exc_info=True)
        info = getattr(doc, "info", {}) or {}
        return {
            "ok": True,
            "path": os.path.abspath(path),
            "parse_ms": round(float(info.get("parse_ms") or 0), 1),
            "text_count": len(texts),
            "layer_count": len(layers),
            "layers": sorted(layers)[:40],
            "fields": fields,
            "name": fields.get("图名") or "",
            "code": fields.get("图号") or "",
            "estimated": True,                  # 快检预估值，正式体检为准
            "note": "cadrender 快扫（模型空间文字）；正式体检仍以 preflight 判据为准。",
        }
    except Exception as e:                      # noqa: BLE001
        _log.warning("cadrender 快扫失败（回退原链路）：%s: %s",
                     type(e).__name__, e, exc_info=True)
        return {"ok": False, "reason": "%s: %s" % (type(e).__name__, str(e)[:160])}
