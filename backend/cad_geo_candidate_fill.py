# -*- coding: utf-8 -*-
"""几何候选行 → VLM 读图回填（名称/材质/规格/图号/数量），人工仍需确认。

用户口径（2026-10-31）：
  「N 个未命名的封闭形状，请人工确认，VLM 可以填写上去数据信息」。

上一版 `cad_geo_candidates` 只登记几何事实（尺寸/面积），名称/材质/图号全空。
本模块在候选行登记之后追加**一次** VLM 读图：把「第几行 / 外接尺寸 / 所属产品」
当**行锚点**，让模型从图面文字与图纸图像里把每行的数据填上。

和「轮廓/几何不是判断依据」的关系（两者不矛盾）：
  · 尺寸只用于**区分是哪一行**，提示词明确禁止拿形状/尺寸/位置猜部件是什么；
  · 名称/材质/图号/规格/数量只能来自图面证据（标注/明细表/球标/标题栏/说明文字）；
  · 找不到证据的字段留空；某行完全无证据就不回填。
  · 几何量（面积/周长/包围盒坐标）一律不进提示词。

合并口径（保守）：
  · 只有模型按编号返回、且至少一个字段通过校验的行才回填；
  · 回填成功的行 `_src` 由 geo 改为 ai —— 进入现有「🤖 待确认」人工确认闭环
    （确认后沉淀成口径样本）；`_geo_candidate` / `_geo_index` / `_geo_fill` 保留，
    界面能看出这一行是「几何候选 + VLM 回填」；
  · 回填不动的行保持 geo 原样（只读、金额 0）；
  · VLM 未配置 / 无图 / 调用失败 / 返回不可解析 → 一律退回，不阻断解析。
"""

from __future__ import annotations

import json
import os
import re

from common.num_parse import to_qty as _safe_qty, to_row_index as _as_index

_MAX_PROMPT_ROWS = 12          # 与候选行登记上限一致；再多模型也看不过来
_MAX_IMAGES = 6                # 多图注意力衰减，6 张足够覆盖候选所在图框
_MAX_NAME = 80
_MAX_TEXT = 120
_PLACEHOLDER_RE = re.compile(r"^待确认构件\s*\d+$")
_BAD_VALUES = {"未知", "待定", "不详", "无法识别", "其他", "其它", "无",
               "-", "—", "none", "null", "n/a", "na", "unknown", "tbd"}


def _clean(v, maxlen):
    """去空白/引号并挡掉「未知/待定」这类伪值；非法类型返回空串。"""
    if v is None or isinstance(v, (dict, list, tuple, bool)):
        return ""
    s = str(v).strip().strip('"').strip("'")
    s = re.sub(r"\s+", " ", s)
    if s.lower() in _BAD_VALUES:
        return ""
    return s[:maxlen]


def _accept_name(v, product_name=""):
    s = _clean(v, _MAX_NAME)
    if not s or _PLACEHOLDER_RE.match(s):
        return ""
    if not any(ch.isalnum() for ch in s):
        return ""
    # 模型把「产品名」当部件名回填 → 丢弃（会变成产品下同名部件残行）
    if product_name and s == product_name:
        return ""
    return s


def _accept_spec(v):
    s = _clean(v, _MAX_TEXT)
    return s if s and re.search(r"\d", s) else ""


def _accept_part_no(v):
    s = _clean(v, 64)
    if not s or not any(ch.isalnum() for ch in s):
        return ""
    return s


def _accept_material(v):
    return _clean(v, _MAX_TEXT)


def _nearby_texts(row, texts, limit=8):
    """候选行范围内/附近的图面文字（**只是线索**，判身份仍由模型结合图像做）。

    程序侧用 bbox 做确定性归拢，等价于「把这张纸上离该形状最近的几句话摘出来」；
    不把尺寸/面积当证据。找不到坐标的文字（标题栏整段等）由全局文字节选兜底。
    """
    b = row.get("bbox")
    if not b or len(b) < 4:
        return []
    try:
        x0, y0, x1, y1 = (float(v) for v in b[:4])
    except (TypeError, ValueError):
        return []
    if x1 <= x0 or y1 <= y0:
        return []
    mx = max((x1 - x0) * 0.15, 50.0)
    my = max((y1 - y0) * 0.15, 50.0)
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    hits, seen = [], set()
    for t in texts or []:
        pos = (t or {}).get("pos")
        if not pos or len(pos) != 2:
            continue
        s = str((t or {}).get("text") or "").strip()
        if len(s) < 2 or s in seen:
            continue
        try:
            px, py = float(pos[0]), float(pos[1])
        except (TypeError, ValueError):
            continue
        if not (x0 - mx <= px <= x1 + mx and y0 - my <= py <= y1 + my):
            continue
        seen.add(s)
        inside = 1 if (x0 <= px <= x1 and y0 <= py <= y1) else 0
        dist = ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5
        hits.append((inside, dist, s[:80]))
    hits.sort(key=lambda x: (x[0], x[1]))
    return [s for _in, _d, s in hits[:limit]]


def _anchors(rows, texts=None, limit=_MAX_PROMPT_ROWS):
    """候选行 → 提示词里的行锚点（编号/尺寸/数量/产品/形状分类 + 附近文字线索）。"""
    out = []
    for i, r in enumerate((rows or [])[:limit]):
        if not isinstance(r, dict):
            continue
        label = _clean(r.get("name"), _MAX_NAME) or ("待确认构件%02d" % (i + 1))
        # ★ 2026-11-08：带上形状分类，给 VLM 更明确的回填方向
        # （长条形型材→提示找线条/拉手/封边；矩形板→提示找面板/侧板/层板）
        shape_cat = _clean(r.get("category"), _MAX_TEXT)
        out.append({
            "index": i + 1,
            "label": label,
            "size": _clean(r.get("spec"), _MAX_TEXT),
            "qty": r.get("qty"),
            "product": _clean(r.get("product_name") or r.get("product_prefix")
                              or r.get("product"), _MAX_NAME),
            "shape_category": shape_cat,
            "hints": _nearby_texts(r, texts),
        })
    return out


def _drawing_texts(prepared, limit=120):
    """图面文字节选：优先复用标准载荷的清洗口径（规格串优先占名额）。"""
    texts = (prepared or {}).get("texts") or []
    try:
        from backend.cad_ai import _clean_texts
        return _clean_texts(texts, limit)
    except Exception:                                         # noqa: BLE001
        out = []
        for t in texts:
            s = str((t or {}).get("text") or "").strip()
            if len(s) >= 2:
                out.append(s[:200])
            if len(out) >= limit:
                break
        return out


def _build_prompt(anchors, texts, meta=None, file_clue="", n_images=0):
    lines = [
        "你是图纸 BOM 填写助手。本图纸的常规解析没有读出任何带名称的部件，"
        "程序只能按图面上显著的封闭轮廓登记了下面 %d 个「待确认构件」。" % len(anchors),
        "请读图（随附 %d 张图纸图像 + 下方图面文字），"
        "为每个构件填写图面上真正写出来的数据。" % n_images,
        "",
        "候选行（编号=程序登记顺序，只用于对应行，**不代表部件身份**）：",
    ]
    for a in anchors:
        bits = ["%d. %s" % (a["index"], a["label"])]
        if a.get("size"):
            bits.append("外接尺寸 %s mm" % a["size"])
        # ★ 2026-11-08：带上形状分类线索（长条形型材/矩形板/圆形等），帮助 VLM 定位
        # 但只是线索，不能当主要依据——铁律里明确说了不能靠形状猜身份
        if a.get("shape_category"):
            bits.append("形状分类：%s" % a["shape_category"])
        try:
            q = int(a.get("qty") or 1)
        except (TypeError, ValueError):
            q = 1
        if q > 1:
            bits.append("轮廓重复 %d 次" % q)
        if a.get("product"):
            bits.append("所属产品「%s」" % a["product"])
        lines.append(" · ".join(bits))
        if a.get("hints"):
            lines.append("   该行范围内/附近的图面文字（线索，需结合图像判断）："
                         + json.dumps(a["hints"], ensure_ascii=False))
    if texts:
        lines += [
            "",
            "图面文字（节选，来自图纸的文字/标注/明细）：",
            json.dumps(texts, ensure_ascii=False),
        ]
    if meta:
        lines += ["", "标题栏线索：", json.dumps(meta, ensure_ascii=False)]
    if file_clue:
        lines += ["", "文件名线索：%s（行业惯例可能含材质/饰面，可作辅助证据）" % file_clue]
    lines += [
        "",
        "铁律：",
        "1. 名称、材质、图号、规格、数量只能来自图面证据：标注文字、明细表、"
        "构件名/球标/件号、块名、标题栏、说明文字。",
        "2. 不得根据形状、尺寸大小、位置猜测部件是什么；尺寸只用于区分是哪一行。"
        "形状分类只是辅助线索（长条形型材→优先找线条/拉手/封边类证据；"
        "矩形板→优先找面板/侧板/层板类证据），不能当主要依据。",
        "3. 找不到证据的字段留空字符串 \"\"，不要填「未知/待定/其他」，更不许编造。",
        "4. 每行最多返回一次，编号必须原样使用 1..%d。" % len(anchors),
        "5. 某行完全没有图面证据 → 不要返回它。",
        "",
        "只输出 JSON（不要解释、不要 ``` 围栏）：",
        '{"fills":[{"index":1,"name":"门板","material":"北美樱桃",'
        '"spec":"600×1500×18","part_no":"","qty":2,'
        '"evidence":"图面标注「主卧衣柜-门板 北美樱桃 2件」"}]}',
    ]
    return "\n".join(lines)


def _parse_fills(text):
    data = None
    try:
        from backend.cad_ai import _extract_json_region
        data, _how = _extract_json_region(text)
    except Exception:                                         # noqa: BLE001
        s = re.sub(r"^```[a-zA-Z0-9_+-]*\s*", "", str(text or "").strip())
        s = re.sub(r"\s*```$", "", s).strip()
        try:
            data = json.loads(s)
        except Exception:                                     # noqa: BLE001
            data = None
    if isinstance(data, dict):
        arr = data.get("fills") or data.get("rows") or data.get("items") or []
        if isinstance(arr, dict):
            arr = [arr]
    elif isinstance(data, list):
        arr = data
    else:
        arr = []
    return [x for x in arr if isinstance(x, dict)]


def _image_part(path, cfg):
    """按语义层同一套降采样口径编码图片；失败返回 None（不阻断）。"""
    try:
        from backend.cad_ai import _img_part
        raw_side = cfg.get("ai_img_max_side")
        try:
            max_side = 0 if raw_side in (None, "") else max(0, int(raw_side))
        except (TypeError, ValueError):
            max_side = 0
        raw_px = cfg.get("ai_img_max_pixels")
        try:
            max_pixels = None if raw_px in (None, "") else max(0, int(raw_px))
        except (TypeError, ValueError):
            max_pixels = None
        return _img_part(path, max_side=max_side, max_pixels=max_pixels)
    except Exception:                                         # noqa: BLE001
        return None


def _ask_default(cfg, messages, timeout=None, max_tokens=4096):
    """默认调用：复用 cad_ai._vlm_chat（重试/退避/关思考/取消都在里面）。"""
    from backend.cad_ai import _vlm_chat
    try:
        _timeout = int(timeout or cfg.get("geo_fill_timeout_s") or 240)
    except (TypeError, ValueError):
        _timeout = 240
    res = _vlm_chat(cfg, messages, timeout=_timeout, max_tokens=max_tokens)
    try:
        return str(res["choices"][0]["message"]["content"] or "")
    except Exception:                                         # noqa: BLE001
        try:
            _err = str((res or {}).get("error") or "")[:200]
        except Exception:                                     # noqa: BLE001
            _err = ""
        raise RuntimeError("模型返回结构异常" + (("（服务端：%s）" % _err) if _err else ""))


def _apply_fills(rows, fills, log):
    """把模型回填合并进候选行；返回回填成功的行数。"""
    filled = 0
    seen = set()
    for f in fills:
        idx = _as_index(f)
        if not idx or idx < 1 or idx > len(rows):
            continue
        if idx in seen:
            continue                       # 同一行只认第一条，避免后条把好值覆盖掉
        seen.add(idx)
        row = rows[idx - 1]
        if not isinstance(row, dict):
            continue
        prod = str(row.get("product_name") or "").strip()
        changed = []
        name = _accept_name(f.get("name"), product_name=prod)
        if name and str(row.get("name") or "").strip() != name:
            row["name"] = name
            changed.append("名称")
        material = _accept_material(f.get("material"))
        if material and str(row.get("material") or "").strip() != material:
            row["material"] = material
            changed.append("材质")
        spec = _accept_spec(f.get("spec"))
        # ★ 2026-11-20：确定性规格（三视图/标注链/轮廓）不允许模型再覆盖。
        #   层板进深图面无标注 → 只能「待补」；模型补的 260/280 没有图面出处。
        _det_spec = bool(row.get("_is_product_row") or row.get("dim_evidence")) or (
            str(row.get("spec_source") or "").strip().lower() not in ("", "ai", "vlm", "model"))
        if spec and not _det_spec and str(row.get("spec") or "").strip() != spec:
            row["spec"] = spec
            changed.append("规格")
        part_no = _accept_part_no(f.get("part_no"))
        if part_no and str(row.get("part_no") or "").strip() != part_no:
            row["part_no"] = part_no
            changed.append("图号")
        qty = _safe_qty(f.get("qty"))
        if qty and int(row.get("qty") or 1) != qty:
            row["qty"] = qty
            row["qty_pending"] = True      # 模型写的数量仍需人工核对
            changed.append("数量")
        if not changed:
            continue
        evidence = _clean(f.get("evidence"), 200)
        row["_src"] = "ai"                 # 进入现有「🤖 待确认」人工确认闭环
        row["_geo_fill"] = True
        row["_geo_index"] = idx
        row["_geo_fill_evidence"] = evidence
        row["needs_confirm"] = True
        row["remark"] = ("程序按图面封闭轮廓登记 → VLM 读图回填%s；仍待人工确认"
                         % (("（证据：%s）" % evidence) if evidence else ""))
        filled += 1
        log.append("[cad] 候选行回填 第 %d 行 → %s%s"
                   % (idx, "、".join(changed),
                      ("（证据：%s）" % evidence) if evidence else ""))
    return filled


def fill_candidates_with_vlm(rows, prepared=None, cfg=None, images=None, chat=None,
                             log=None, timeout=None, max_tokens=4096,
                             max_images=_MAX_IMAGES):
    """让 VLM 按图面证据回填候选行；就地修改 rows，返回统计 dict。

    chat: 测试注入用 —— `chat(cfg, messages) -> 模型文本`；None 时走 _vlm_chat。
    失败/未配置/无结果一律不抛异常（取消信号除外），候选行保持几何原样。
    """
    log = log if log is not None else []
    stats = {"ok": False, "filled": 0, "asked": 0, "reason": ""}
    if not rows:
        stats["reason"] = "无候选行"
        return stats
    cfg = cfg or {}
    if not (cfg.get("base_url") and cfg.get("model")):
        stats["reason"] = "未配置 VLM（base_url/model）"
        return stats

    anchors = _anchors(rows, texts=(prepared or {}).get("texts"))
    stats["asked"] = len(anchors)
    if not anchors:
        stats["reason"] = "候选行没有可回填的行锚点"
        return stats

    imgs = []
    for p in images or []:
        p = str(p or "")
        if p and os.path.isfile(p) and p not in imgs:
            imgs.append(p)
    try:
        imgs = imgs[:max(0, int(max_images))]
    except (TypeError, ValueError):
        imgs = imgs[:_MAX_IMAGES]
    if not imgs:
        log.append("[cad] 候选行回填：没有可用图纸图像 → 仅按图面文字回填（可靠性低）")

    titleblock = (prepared or {}).get("titleblock") or {}
    meta = {k: titleblock.get(k) for k in
            ("drawing_no", "name", "spec", "material_lines", "tech_notes")
            if titleblock.get(k)}
    src = str((prepared or {}).get("src_path") or (prepared or {}).get("dxf_path") or "")
    clue = os.path.splitext(os.path.basename(src))[0] if src else ""
    prompt = _build_prompt(anchors, _drawing_texts(prepared), meta=meta,
                           file_clue=clue, n_images=len(imgs))

    content = [{"type": "text", "text": prompt}]
    for p in imgs:
        part = _image_part(p, cfg)
        if part:
            content.append(part)
    messages = [{"role": "user", "content": content}]

    log.append("[cad] 候选行回填：向 VLM 提交 %d 行（图 %d 张，模型 %s）"
               % (len(anchors), len(imgs), cfg.get("model") or "?"))
    try:
        if chat is None:
            text = _ask_default(cfg, messages, timeout=timeout, max_tokens=max_tokens)
        else:
            text = chat(cfg, messages)
    except InterruptedError:
        raise
    except Exception as e:                                    # noqa: BLE001
        stats["reason"] = "VLM 调用失败：%s: %s" % (type(e).__name__, str(e)[:120])
        log.append("[cad] 候选行回填未完成（保留几何只读行）：" + stats["reason"])
        return stats

    fills = _parse_fills(text)
    if not fills:
        stats["reason"] = "模型未返回可用的回填结果"
        log.append("[cad] 候选行回填：%s（保留几何只读行）" % stats["reason"])
        stats["ok"] = True
        return stats

    filled = _apply_fills(rows, fills, log)
    stats["filled"] = filled
    stats["ok"] = True
    if filled:
        log.append("[cad] 候选行 VLM 回填：请求 %d 行 → 回填 %d 行"
                   "（其余无图面证据，保持几何只读）" % (len(anchors), filled))
    else:
        stats["reason"] = "模型回填内容未通过校验"
        log.append("[cad] 候选行 VLM 回填：%s（保持几何只读）" % stats["reason"])
    return stats
