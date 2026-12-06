# -*- coding: utf-8 -*-
"""修复「图片解析出来的历史 BOM」：补产品外廓 + 让材料行吃 AI 估算尺寸。

背景
----
旧版图片 BOM 只有 VLM 文本 spec，材料行 net_dims 一律按采购主档取数，
没有主档就写 0；产品行也没有 net_l/net_w/net_h/outline。升级后的新解析
已经能在落库前跑 `biz_vlm_finalize._attach_image_geometry`，但**历史记录**
不会自动重跑，页面仍然显示 0。

这个脚本不重跑 VLM（不花模型调用），只做确定性的几何/编号/尺寸回填：
  1. 用原图跑 `biz_image_geometry.analyze`，生成 ai_outline/ai_silhouette/ai_geometry.json；
  2. 图片 BOM 编号统一为 `图2-A1` 形式；
  3. 所有行写 _ai_image_bom / ai_dims；产品根行写 net + outline；
  4. 通过 db_save_parse 唯一落库漏斗重新派生材料并入库。

用法：
  .venv\\Scripts\\python.exe scripts\\repair_image_bom.py 图2
  .venv\\Scripts\\python.exe scripts\\repair_image_bom.py 图2 --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _backup(rec, key):
    path = os.path.join(ROOT, "_scratch", "repair_backup_%s.json" % key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=2, default=str)
    return path


def repair(key, dry_run=False):
    from backend import engine_bom as m
    from business_logic.biz_vlm_finalize import (
        _attach_image_geometry, _image_identity, _safe_product_no,
    )
    from common.net_dims import net_dims_with_source

    rec = m.db_load_parse(key) or {}
    if not rec:
        raise SystemExit("找不到解析记录：%s" % key)
    if str(rec.get("source") or "") not in ("img", "genbom"):
        raise SystemExit("不是图片 BOM，跳过：%s（source=%s）" % (key, rec.get("source")))
    pdf_path = str(rec.get("pdf_path") or "")
    if not pdf_path or not os.path.isfile(pdf_path):
        raise SystemExit("原图不存在：%s" % pdf_path)

    parts = [dict(p) for p in (rec.get("parts") or []) if isinstance(p, dict)]
    asms = [dict(a) for a in (rec.get("assemblies") or []) if isinstance(a, dict)]
    old_asm = {}
    for a in asms:
        code = str(a.get("part_no") or "").strip()
        name = str(a.get("name") or "").strip()
        if code and name:
            old_asm[code] = name

    # 旧记录里 parent/source 存的是 -A1 这类部件编码；图片编号重排前先换回部件名，
    # 否则 _image_identity 认不出层级，所有部件都会掉成 图2-U*。
    for p in parts:
        for field in ("parent", "source"):
            v = str(p.get(field) or "").strip()
            if v in old_asm:
                p[field] = old_asm[v]

    # 上一轮自动派生的基材行（_mat_of 指向宿主）不保留：db_save_parse 会按新的
    # 宿主键重新派生，否则会出现同名两套材料行。真实采购材料（皮革/海绵/五金）保留。
    parts = [p for p in parts if not str(p.get("_mat_of") or "").strip()]

    product_no = _safe_product_no(key)
    _image_identity(asms, parts, product_no)
    for a in asms:
        a.setdefault("qty", 1)

    geo = _attach_image_geometry(
        parts, asms, pdf_path, key, rec.get("img_dir") or "",
        None, rec.get("product_name") or "", product_no)

    for p in parts:
        if p.get("_is_product_root"):
            continue
        dims = p.get("ai_dims") or []
        if any(dims):
            p["net_l"], p["net_w"], p["net_h"] = dims[:3]
            p["net_src"] = "ai_est"

    print("[repair] key=%s 原图=%s" % (key, pdf_path))
    print("[repair] 产品号=%s 部件=%d 行=%d 几何=%s"
          % (product_no, len(asms), len(parts),
             (geo or {}).get("overall")))
    for p in parts[:8]:
        print("   ", p.get("part_no"), p.get("name"), p.get("net_l"), p.get("net_w"),
              p.get("net_h"), net_dims_with_source(p)[1])
    if dry_run:
        print("[repair] dry-run：未写库（备份仍保存在 _scratch）")
        return rec

    backup = _backup(rec, key)
    print("[repair] 原记录备份：%s" % backup)
    ok = m.db_save_parse(
        key,
        pdf_path=pdf_path,
        product_name=rec.get("product_name") or "",
        product_no=product_no,
        img_dir=rec.get("img_dir") or "",
        page_count=int(rec.get("page_count") or 1),
        parts=parts,
        assemblies=asms,
        source="img",
        register_drawing=True,
        requirements=rec.get("requirements") or {},
    )
    print("[repair] db_save_parse => %s" % ok)
    if not ok:
        raise SystemExit("落库失败：%s" % key)

    # 复核：读回落库结果，按全项目唯一入口 net_dims 再看一遍材料行。
    rec2 = m.db_load_parse(key) or {}
    print("[repair] 落库后 parts=%d" % len(rec2.get("parts") or []))
    for p in (rec2.get("parts") or []):
        if str(p.get("category") or "") == "材料":
            d, s = net_dims_with_source(p)
            print("   材料 %-24s %s×%s×%s src=%s flag=%s"
                  % (p.get("name"), d[0], d[1], d[2], s, p.get("_ai_image_bom")))
    return rec2


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("key")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    repair(args.key, dry_run=args.dry_run)
