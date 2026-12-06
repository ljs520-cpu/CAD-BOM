# -*- coding: utf-8 -*-
"""无明细栏图纸的 VLM 结构补全（2026-10-21）。

用户口径
--------
· 没有明细栏时，也要用 VLM 把结构和数据识别出来；
· 总图（三视图）看「数量 + 名称」，细节图看「下级部件的数量 + 名称」。

与 cad_frame_parts 的分工（互补、不重复）
--------------------------------------
· cad_frame_parts：标题栏「部件名称」→ 名称；图上写明的 `nPC/套` → 数量；材质/颜色/型号；
· 本模块：只补**图上没写明或多义**的数量（玻璃 1 还是 2、柜门/抽屉几套），
  以及标题栏没名字的细节图（要求模型**引用图上原文**作证据，引不到就不采用）。

三条红线（长期口径）
------------------
① 不造数：模型输出必须带 evidence；命名类还要能在该图框文字里找到原文，否则不采纳；
② 不覆盖：只填空值 —— 图纸写明 / 确定性规则已判定的数量一律不动；
③ 不阻塞：出图与调用都可取消，失败只记日志，绝不影响已解析出的 BOM。

★ 2026-10-22（用户口径）：三条取数路径都要经过、AI 一定要参与。
  因此①②已给全数据时**仍然读图**，只是改为「校验」模式：
  已有值只比对（不一致记日志、保留①②值），不覆盖；未写明的值照常补。

为什么单独渲染而不用现有图框缓存
------------------------------
解析层按需出图只服务语义层，album 路径走的是确定性解析、根本不出图；
而整份 DXF 全量渲染 58 框代价过大。这里只渲染「每条带一张三视图 + 未命名细节图」，
并把成图与源指纹写进 `_manifest.json` —— 同一份图纸再解析时零渲染直接复用。
"""

import json
import os
import re
import time

from backend.cad_frame_parts import (
    _band_of, _compact, _inside, _norm, _NOT_A_NAME, _txt,
)
from common.num_parse import to_qty as _safe_qty

_MANIFEST = "_manifest.json"
_DEFAULT_PX_CAP = 4096       # 4k 宽足够看清数量标注/标题栏取值；0 = 原清晰度
# 能看出「整套产品有哪些件」的视图名；结构图/安装图只画局部，排在后面兜底
_VIEW_FIRST = ("三视图", "总图", "总装图", "装配图", "外观图", "效果图")


def _idx_of(v, default=None):
    """图框下标转换。0 是合法下标（`v or -1` 会把 0 当假值丢掉）。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _cy(fr):
    return (float(fr.get("y0", 0)) + float(fr.get("y1", 0))) / 2.0


def _boxes(fs):
    out = []
    for f in fs or []:
        try:
            out.append([round(float(f.get("x0", 0)), 1), round(float(f.get("y0", 0)), 1),
                        round(float(f.get("x1", 0)), 1), round(float(f.get("y1", 0)), 1)])
        except (TypeError, ValueError):
            return None
    return out


def plan_frames(products, harvested, max_frames=12):
    """从 album products + 图框收割结果里挑出「值得问模型」的图框。

    返回 {"items":[{band, frame_index, view, wanted, verify}], "unnamed":[...]}
    · 有数量空缺 → verify=False，只问缺的那些部件；
    · ①②已给全 → verify=True，问全部部件做校验（用户口径：AI 一定要参与），
      已有值只比对不覆盖。
    """
    bands, prods_by_band = [], {}
    for p in products or []:
        if p.get("_album_band") is None:
            continue
        b = round(float(p["_album_band"]), 1)
        if b not in prods_by_band:
            bands.append(b)
            prods_by_band[b] = []
        prods_by_band[b].append(p)
    if not bands:
        return {"items": [], "unnamed": []}

    parts, generals, unnamed = {}, {}, []
    for h in harvested or []:
        fr = h.get("frame") or {}
        if not fr:
            continue
        b = _band_of(_cy(fr), bands)
        if b is None:
            continue
        if h.get("kind") == "part" and h.get("name"):
            parts.setdefault(b, []).append(h)
        elif h.get("kind") == "general" and h.get("name"):
            generals.setdefault(b, []).append(h)
        elif h.get("kind") == "unnamed":
            unnamed.append({"band": b, "frame_index": _idx_of(h.get("index"), 0)})

    items = []
    for b in bands:
        rows = (prods_by_band[b][0].get("rows") or [])
        row_qty = {_norm(r.get("name")): str(r.get("qty") or "").strip() for r in rows}
        names_all, _seen = [], set()
        for h in parts.get(b, []):
            nm = h.get("name")
            k = _norm(nm)
            if not nm or k in _seen:
                continue
            _seen.add(k)
            names_all.append(nm)
        want = [nm for nm in names_all if not row_qty.get(_norm(nm))]
        verify = False
        if not want:
            # ★ 2026-10-22（用户口径）：三条路径都要经过、AI 一定要参与。
            #   ①② 已给全数量时仍然读总图，改为「校验」：已有值只比对、不覆盖。
            if not names_all:
                continue
            want = names_all
            verify = True
        gf = generals.get(b) or []
        if not gf:
            continue                             # 没有总图就没有「看数量」的依据
        gf.sort(key=lambda h: (0 if _norm(h.get("name")) in
                               {_norm(x) for x in _VIEW_FIRST} else 1,
                               abs(_cy(h.get("frame") or {}) - b)))
        items.append({"band": b, "frame_index": _idx_of(gf[0].get("index"), 0),
                      "view": str(gf[0].get("name") or "总图"),
                      "wanted": want, "verify": verify})
    # 有缺口的信息价值更高 → 先问；纯校验项排后面
    items.sort(key=lambda it: (0 if not it.get("verify") else 1, -len(it["wanted"])))
    return {"items": items[:max(0, int(max_frames or 0))], "unnamed": unnamed}


def _frame_hint(texts, fr, limit=28):
    """图框内文字 → 提示词线索（尺寸串/材质/数量优先，别被标题栏碎片淹没）。"""
    blobs = []
    for t in (texts or []):
        if not _inside(t, fr):
            continue
        s = str(t.get("text") or "").strip()
        if len(s) < 2:
            continue
        blobs.append(s[:60])
    blobs = list(dict.fromkeys(blobs))

    def _rank(s):
        if re.search(r"\d", s) and re.search(r"[*×xXØΦ]", s):
            return 0                           # 规格串
        if any(k in s for k in ("材质", "颜色", "规格", "型号", "数量", "PC", "套")):
            return 1
        if re.search(r"\d", s):
            return 2
        return 3
    return " / ".join(sorted(blobs, key=_rank)[:max(0, int(limit))])


def plan_structure(products, harvested, texts=None, max_frames=8, batch_size=4,
                   skip_indexes=None):
    """挑「部件细节图」交给技能专家读图补 名称/规格/数量/工序。

    只看还有空缺的行（缺 spec/qty/unit/make_type/processes），按缺口权重排序，
    预算内取前 N 张；同一条产品带的图框分批（一个产品上下文一次调用）。
    返回 {"batches":[{band, product, entries:[...]}], "items":[...]}。
    """
    try:
        from backend import cad_skill_expert as _EX
    except Exception:                                        # noqa: BLE001
        return {"batches": [], "items": []}
    skip = set()
    for x in (skip_indexes or []):
        try:
            skip.add(int(x))
        except (TypeError, ValueError):
            pass
    bands, prods_by_band = [], {}
    for p in products or []:
        if p.get("_album_band") is None:
            continue
        try:
            b = round(float(p["_album_band"]), 1)
        except (TypeError, ValueError):
            continue
        if b not in prods_by_band:
            bands.append(b)
            prods_by_band[b] = []
        prods_by_band[b].append(p)
    if not bands:
        return {"batches": [], "items": []}

    parts_by_band = {}
    for h in harvested or []:
        if h.get("kind") != "part" or not h.get("name"):
            continue
        fr = h.get("frame") or {}
        if not fr:
            continue
        b = _band_of(_cy(fr), bands)
        if b is not None:
            parts_by_band.setdefault(b, []).append(h)

    entries = []
    for b in bands:
        items = _EX.gap_items(products, b)
        if not items:
            continue
        by_ref = {_norm(it.get("ref")): it for it in items}
        product = str((prods_by_band[b][0].get("name") or "")) if prods_by_band[b] else ""
        seen = set()
        for h in parts_by_band.get(b, []):
            fi = _idx_of(h.get("index"), None)
            if fi is None or fi in skip or fi in seen:
                continue
            it = by_ref.get(_norm(h.get("name")))
            if it is None:
                continue
            sc = _EX.score(it)
            if sc <= 0:
                continue
            seen.add(fi)
            entries.append({"band": b, "frame_index": fi, "name": h.get("name"),
                            "harvest": h, "item": it, "product": product,
                            "hint": _frame_hint(texts, h.get("frame") or {}),
                            "score": sc})
    entries.sort(key=lambda e: -e["score"])
    entries = entries[:max(0, int(max_frames or 0))]
    if not entries:
        return {"batches": [], "items": []}

    step = max(1, int(batch_size or 1))
    grouped = {}
    for e in entries:
        grouped.setdefault(e["band"], []).append(e)
    batches = []
    for b, es in grouped.items():
        es.sort(key=lambda e: e["frame_index"])
        for i in range(0, len(es), step):
            chunk = es[i:i + step]
            batches.append({"band": b, "product": chunk[0]["product"], "entries": chunk})
    return {"batches": batches, "items": entries}


def _walk_rendered(path, out_dir, picks, log, px_cap):
    """渲染 picks（[{index, frame}]）→ {index: file}；同源同布局直接复用。"""
    try:
        src = os.stat(path)
        src_sig = "%s|%d|%d|%s" % (os.path.abspath(path), int(src.st_size),
                                   int(src.st_mtime_ns), px_cap)
    except Exception:                                        # noqa: BLE001
        src_sig = ""
    want_boxes = _boxes([p["frame"] for p in picks])
    mf = os.path.join(out_dir, _MANIFEST)
    try:
        if src_sig and want_boxes:
            with open(mf, "r", encoding="utf-8") as f:
                old = json.load(f) or {}
            if (old.get("sig") == src_sig
                    and [x.get("box") for x in old.get("items") or []] == want_boxes):
                got, bad = {}, False
                for it in old.get("items") or []:
                    fp = str(it.get("file") or "")
                    if not fp:              # 上次就是空白框（没渲出图）→ 保持空白
                        continue
                    if not os.path.isfile(fp) or os.path.getmtime(fp) < os.path.getmtime(path):
                        bad = True
                        break
                    got[int(it["index"])] = fp
                if not bad:
                    log.append("[cad] VLM 读图：复用已渲图 %d 张（源指纹命中，零渲染）"
                               % len(got))
                    return got
    except Exception:                                        # noqa: BLE001
        pass

    from frontend import biz_frame_render as _R
    os.makedirs(out_dir, exist_ok=True)
    names = ["vlm_%02d" % int(p["index"]) for p in picks]
    # ★ 2026-10-22：内存紧张时**串行**。本机实测（15.7G 物理内存、空闲 ~4G）：
    #   2 进程并行各持 1GB DXF → 换页，单帧 wall 从 64s 劣化到 6min+；
    #   串行 1 进程（~0.75G）总耗时反而短。内存够（≥2×1.6G + 余量）才并行。
    _serial = len(picks) < 2
    _free = None
    if not _serial:
        try:
            _free = float(_R._avail_ram_gb())
            _serial = _free < 3.6
        except Exception:                                    # noqa: BLE001
            _serial = False
    _eta = int(round((len(picks) * 65.0 + 100.0) / (1 if _serial else 2) / 60.0))
    log.append("[cad] VLM 读图：渲染 %d 张图框（%s%s），预计 ~%d 分钟（成图按源指纹缓存，"
               "二次解析零渲染）"
               % (len(picks), "串行" if _serial else "并行",
                  "，可用内存 %.1fGB" % _free if _free is not None else "", max(1, _eta)))
    t0 = time.time()
    recs = _R._cad_render_frames_vector(
        path, [p["frame"] for p in picks], out_dir, log,
        frame_nos=names, px_cap=px_cap, keep_dark=True, _no_parallel=_serial)
    got = {}
    # ★ 2026-10-22：多进程按块并发返回，记录里的 index 是**传入列表内的位置**（0..n-1），
    #   不是图框号 → 只能按文件名（vlm_<图框号>.png）回映，否则成图全挂错产品。
    name_of_pick = {_idx_of(p["index"]): "vlm_%02d" % int(p["index"]) for p in picks}
    by_name = {v.lower(): k for k, v in name_of_pick.items()}
    for pos, r in enumerate(recs or []):
        fp = str(r.get("file") or "")
        if not fp or not os.path.isfile(fp):
            continue
        stem = os.path.splitext(os.path.basename(fp))[0].lower()
        gi = by_name.get(stem)
        if gi is None:
            gi = _idx_of(r.get("index"))
            if gi not in name_of_pick:
                gi = _idx_of(picks[pos]["index"]) if pos < len(picks) else None
        if gi is not None:
            got[gi] = fp
    log.append("[cad] VLM 读图：渲染 %d/%d 帧，用时 %.1fs"
               % (len(got), len(picks), time.time() - t0))
    if src_sig and want_boxes:
        try:
            items = [{"index": int(p["index"]), "box": want_boxes[i],
                      "file": got.get(int(p["index"]), "")}
                     for i, p in enumerate(picks)]
            with open(mf, "w", encoding="utf-8") as f:
                json.dump({"sig": src_sig, "px_cap": px_cap, "items": items},
                          f, ensure_ascii=False)
        except Exception:                                    # noqa: BLE001
            pass
    return got


from business_logic import biz_skill_files as _skf
_QTY_PROMPT  = _skf.read_skill_file('system', 'references/frame_qty.md') or ''
_NAME_PROMPT = _skf.read_skill_file('system', 'references/frame_name.md') or ''


def _items_of(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("items"), list):
            return data["items"]
        if isinstance(data.get("name"), str):
            return [data]
    return []


def _ask_items(cfg, img, prompt, max_tokens=1200):
    from business_logic import biz_vlm_parse as VP
    data = VP._call_vlm(None, img, prompt, _max_tokens=max_tokens)
    return _items_of(data)


def _apply_qty(products, band, got, log):
    """把模型给的数量填到该带所有 SKU 的同名**空**数量行上。

    ★ 2026-10-22（用户口径）：三条路径都要经过，但①②优先 —— 已有值只比对、
      绝不覆盖。返回 (filled, existing, conflicts)：
      filled    本次补上的行数；
      existing  命中已有①②值的行数（③ 未覆盖）；
      conflicts {name: (确定性值, 视觉值)} 不一致项，供日志核对。
    """
    filled = existing = 0
    conflicts = {}
    for p in products or []:
        try:
            if p.get("_album_band") is None or round(float(p["_album_band"]), 1) != band:
                continue
        except (TypeError, ValueError):
            continue
        for r in p.get("rows") or []:
            v = got.get(_norm(r.get("name")))
            if not v:
                continue
            cur = str(r.get("qty") or "").strip()
            if cur:
                existing += 1
                cn = _safe_qty(cur, 99)
                if cn is not None and cn != v["qty"]:
                    conflicts[_norm(r.get("name"))] = (cur, v["qty"])
                continue
            r["qty"] = v["qty"]
            r["_qty_src"] = "vlm"
            r["_qty_evidence"] = v.get("evidence") or ""
            filled += 1
    return filled, existing, conflicts


def enrich_album_with_vlm(products, frames, texts, path, out_dir, harvested, cfg=None,
                          log=None, cancel_event=None, progress_cb=None,
                          max_frames=12, budget_s=600, struct_max_frames=8,
                          struct_batch=4, skill_repair=True):
    """主入口：挑图框 → 渲图 → 问模型 → 只填空值。

    products 会被就地修改（只补空数量/空名称/空规格/空工序）；harvested 是
    cad_frame_parts 的收割结果。返回统计 dict；任何失败都不抛（除取消）。

    ★ 2026-10-22（用户口径）：图纸没有明细栏时，名称/规格/数量/工序都要靠 AI 从
      图面判断。本函数分两段：
        ① 总图读数量（原有逻辑，verify 模式只比对不覆盖）；
        ② **部件细节图 + 技能专家**：按缺口挑图框、分批读图，补
           spec/qty/unit/make_type/processes（`cad_skill_expert`），
           再做按桶机检与定点修复。全部只填空值。
    """
    log = log if log is not None else []
    cfg = cfg or {}
    harvested = harvested or []
    try:
        from backend import cad_skill_expert as _EX
    except Exception:                                        # noqa: BLE001
        _EX = None
    st = {"frames": 0, "calls": 0, "qty": 0, "named": 0,
          "checked": 0, "conflict": 0, "elapsed": 0.0,
          "struct_frames": 0, "struct_calls": 0, "spec": 0, "unit": 0,
          "make": 0, "proc": 0, "skill_err": 0, "repaired": 0}
    t0 = time.time()

    def _cancelled():
        try:
            return bool(cancel_event is not None and cancel_event.is_set())
        except Exception:                                    # noqa: BLE001
            return False

    plan = plan_frames(products, harvested, max_frames=max_frames)
    # ★ 细节图规划：只看还有缺口的行（spec/qty/unit/make_type/processes）。
    _skip_frames = {it.get("frame_index") for it in plan["items"]}
    _skip_frames |= {u.get("frame_index") for u in plan["unnamed"]}
    splan = (plan_structure(products, harvested, texts=texts,
                            max_frames=struct_max_frames,
                            batch_size=struct_batch,
                            skip_indexes=_skip_frames)
             if _EX is not None else {"batches": [], "items": []})
    struct_indexes = {e["frame_index"] for bt in splan["batches"]
                      for e in bt["entries"]}
    by_index = {_idx_of(h.get("index")): h for h in harvested
                if _idx_of(h.get("index")) is not None}
    named_idx = set()
    picks, wanted_by_frame, band_of_pick = [], {}, {}
    for it in plan["items"]:
        picks.append({"index": it["frame_index"],
                      "frame": (by_index.get(int(it["frame_index"])) or {}).get("frame")})
        wanted_by_frame[it["frame_index"]] = it
        band_of_pick[it["frame_index"]] = it["band"]
    unnamed = [u for u in plan["unnamed"] if u.get("frame_index") is not None]
    for u in unnamed:
        picks.append({"index": u["frame_index"],
                      "frame": (by_index.get(int(u["frame_index"])) or {}).get("frame")})
        band_of_pick[u["frame_index"]] = u.get("band")
    for e in splan["items"]:
        picks.append({"index": e["frame_index"],
                      "frame": (by_index.get(int(e["frame_index"])) or {}).get("frame")})
    picks = [p for p in picks if p["frame"]]
    seen, uniq = set(), []
    for p in picks:
        if p["index"] in seen:
            continue
        seen.add(p["index"])
        uniq.append(p)
    picks = uniq
    if not picks:
        log.append("[cad] ③ 视觉读图：没有可问的图框（无总图/无部件行）→ 本张图 AI 无可校验对象")
        return st

    px_cap = cfg.get("album_frame_px_cap", _DEFAULT_PX_CAP)
    try:
        px_cap = int(px_cap)
    except (TypeError, ValueError):
        px_cap = _DEFAULT_PX_CAP
    if px_cap <= 0:
        px_cap = None
    if _cancelled():
        raise InterruptedError("已取消")
    if progress_cb:
        try:
            progress_cb(0.05, "VLM 读图 · 渲染 %d 张图框" % len(picks))
        except Exception:                                    # noqa: BLE001
            pass
    imgs = _walk_rendered(path, out_dir, picks, log, px_cap)
    if _cancelled():
        raise InterruptedError("已取消")
    st["frames"] = len(imgs)
    if not imgs:
        log.append("[cad] VLM 读图：未取到任何图框成图 → 跳过（确定性结果照常）")
        return st

    prod_by_band = {}
    for p in products or []:
        if p.get("_album_band") is None:
            continue
        try:
            prod_by_band.setdefault(round(float(p["_album_band"]), 1),
                                    str(p.get("name") or ""))
        except (TypeError, ValueError):
            continue

    # 产品名全空时退到**文件名**（不含扩展名）：无名图册至少保留品类线索，
    # 如 Module Sofa-Seat module.dwg → 沙发专家；再空才是占位名。
    _stem = os.path.splitext(os.path.basename(str(path or "")))[0].strip()

    def _prod_name(band):
        return (prod_by_band.get(band)
                or (str(products[0].get("name") or "") if products else "")
                or _stem or "该产品")

    for _pi, p in enumerate(picks):
        if _cancelled():
            raise InterruptedError("已取消")
        if time.time() - t0 > float(budget_s or 0) > 0:
            log.append("[cad] VLM 读图：超出时间预算 %.0fs → 剩余图框不再调用" % float(budget_s))
            break
        if progress_cb:
            try:
                progress_cb(min(0.95, 0.1 + 0.85 * (_pi + 1) / len(picks)), "VLM 读图")
            except Exception:                                # noqa: BLE001
                pass
        gi = int(p["index"])
        img = imgs.get(gi)
        if not img:
            continue
        if gi in struct_indexes:
            continue                      # 细节图在下面按批走「技能专家读图」
        it = wanted_by_frame.get(gi)
        if it:
            names = [x for x in it["wanted"] if x]
            if not names:
                continue
            prompt = _QTY_PROMPT.format(product=_prod_name(it["band"]),
                                        view=it.get("view") or "总图",
                                        names="、".join(names))
            try:
                items = _ask_items(cfg, img, prompt)
            except InterruptedError:
                raise
            except Exception as e:                           # noqa: BLE001
                log.append("[cad] VLM 读图失败（图框 %d，不阻断）：%s: %s"
                           % (gi, type(e).__name__, str(e)[:120]))
                continue
            st["calls"] += 1
            got = {}
            for r in items or []:
                if not isinstance(r, dict):
                    continue
                nm = str(r.get("name") or "").strip()
                hit = next((x for x in names if _norm(x) == _norm(nm)), None)
                q = _safe_qty(r.get("qty"), 99)
                ev = str(r.get("evidence") or "").strip()
                if not hit or not q or not ev:
                    continue
                got[_norm(hit)] = {"qty": q, "evidence": ev}
            if got:
                _f, _e, _c = _apply_qty(products, it["band"], got, log)
                st["qty"] += _f
                st["checked"] += _e
                if _c:
                    st["conflict"] += len(_c)
                    for _nm, (_dv, _vv) in _c.items():
                        log.append("[cad] ③ 视觉校验不一致（带 y=%.0f）：%s ①②值=%s，视觉=%s"
                                   " → 保留①②值" % (it["band"], _nm, _dv, _vv))
                log.append("[cad] ③ 视觉读数量（带 y=%.0f%s）：%s"
                           % (it["band"], "，校验" if it.get("verify") else "",
                              "、".join("%s×%d" % (k, v["qty"]) for k, v in got.items())))
            continue
        # —— 未命名细节图：只接受「能在该图框文字里找到原文」的名称 ——
        fr = p["frame"]
        ins = [t for t in (texts or []) if _inside(t, fr)]
        blob = "".join(_compact(_txt(t)) for t in ins)
        try:
            items = _ask_items(cfg, img, _NAME_PROMPT.format(
                product=_prod_name(band_of_pick.get(gi))), max_tokens=600)
        except InterruptedError:
            raise
        except Exception as e:                               # noqa: BLE001
            log.append("[cad] VLM 命名失败（图框 %d，不阻断）：%s: %s"
                       % (gi, type(e).__name__, str(e)[:120]))
            continue
        st["calls"] += 1
        for r in items or []:
            if not isinstance(r, dict):
                continue
            nm = _compact(str(r.get("name") or ""))
            ev = _compact(str(r.get("evidence") or ""))
            ok = (2 <= len(nm) <= 8
                  and all("\u4e00" <= ch <= "\u9fff" for ch in nm)
                  and nm not in _NOT_A_NAME
                  and len(ev) >= 2 and ev in blob)
            if not ok:
                continue
            for h in harvested:
                if _idx_of(h.get("index")) == gi:
                    h["name"] = nm
                    h["kind"] = "part"
                    break
            st["named"] += 1
            named_idx.add(gi)
            log.append("[cad] VLM 命名（图框 %d）：%s（证据：%s）" % (gi, nm, ev[:30]))
            break

    # ★ 2026-10-22：命名轮会新挂出部件行（无明细栏 = 先认名，再补规格/工序）。
    #   先挂行，再按**最新缺口**重排细节图 —— 否则本轮刚认出的件要等下次解析才补数据。
    if st["named"] and _EX is not None:
        try:
            from backend.cad_frame_parts import attach_parts_to_band_products
            attach_parts_to_band_products(products, harvested, log=log)
            _more = plan_structure(products, harvested, texts=texts,
                                   max_frames=struct_max_frames,
                                   batch_size=struct_batch,
                                   skip_indexes=(_skip_frames - named_idx)
                                   | struct_indexes)
            _new = []
            for _bt in _more.get("batches") or []:
                _ents = [e for e in (_bt.get("entries") or [])
                         if int(e["frame_index"]) not in struct_indexes]
                if not _ents:
                    continue
                _bt = dict(_bt, entries=_ents)
                splan["batches"].append(_bt)
                splan["items"].extend(_ents)
                struct_indexes.update(int(e["frame_index"]) for e in _ents)
                _new.extend(_ents)
            # 新排到的图框还没渲过 → 渲到独立子目录（不冲掉主清单的成图缓存）
            _need, _seen_new = [], set()
            for e in _new:
                fi = int(e["frame_index"])
                if fi in imgs or fi in _seen_new:
                    continue
                fr = (by_index.get(fi) or {}).get("frame")
                if fr:
                    _seen_new.add(fi)
                    _need.append({"index": fi, "frame": fr})
            if _need:
                _cap = max(1, min(len(_need), int(struct_batch or 4)))
                _left = float(budget_s or 0) - (time.time() - t0)
                if float(budget_s or 0) > 0 and _left < 70.0 * (len(_need[:_cap]) + 1):
                    log.append("[cad] ③ 技能专家读图：剩余预算不足，本次不再额外渲图 %d 张"
                               "（成图已缓存，下轮解析直接复用）" % len(_need))
                else:
                    imgs.update(_walk_rendered(
                        path, os.path.join(out_dir, "_struct"),
                        _need[:_cap], log, px_cap) or {})
                    st["frames"] = len(imgs)
        except Exception as e:                               # noqa: BLE001
            log.append("[cad] 命名后重排细节图失败（不阻断）：%s: %s"
                       % (type(e).__name__, str(e)[:100]))

    # ===== ② 部件细节图：技能专家读图 → 补 名称/规格/数量/工序 =====
    try:
        from business_logic import biz_vlm_parse as _VP
    except Exception:                                        # noqa: BLE001
        _VP = None
    _band_ctx = {}
    if _EX is not None and _VP is not None:
        for _bi, bt in enumerate(splan.get("batches") or []):
            if _cancelled():
                raise InterruptedError("已取消")
            if time.time() - t0 > float(budget_s or 0) > 0:
                log.append("[cad] ③ 技能专家读图：超出时间预算 %.0fs → 剩余细节图不再调用"
                           % float(budget_s))
                break
            ents = [e for e in (bt.get("entries") or [])
                    if imgs.get(int(e["frame_index"]))]
            imgs_bt = [imgs[int(e["frame_index"])] for e in ents]
            if not ents:
                continue
            band = bt.get("band")
            pname = bt.get("product") or _prod_name(band)
            if progress_cb:
                try:
                    progress_cb(min(0.96, 0.2 + 0.7 * (_bi + 1)
                                    / max(1, len(splan.get("batches") or []))),
                                "技能专家读图 %d/%d" % (_bi + 1, len(splan["batches"])))
                except Exception:                            # noqa: BLE001
                    pass
            rules, _bk, _cats = _EX.expert_block(
                [e.get("item") for e in ents], pname, log)
            prompt = _EX.build_prompt(pname, ents, rules)
            try:
                if len(imgs_bt) > 1:
                    data = _VP._call_vlm_multi(None, imgs_bt, prompt, _max_tokens=8192)
                else:
                    data = _VP._call_vlm(None, imgs_bt[0], prompt, _max_tokens=4096)
            except InterruptedError:
                raise
            except Exception as e:                           # noqa: BLE001
                log.append("[cad] ③ 技能专家读图失败（带 y=%s，不阻断）：%s: %s"
                           % (band, type(e).__name__, str(e)[:120]))
                continue
            st["struct_calls"] += 1
            st["struct_frames"] += len(imgs_bt)
            parsed = _EX.parse_batch(data, len(ents))
            _ast, _applied = _EX.apply_batch(products, band, ents, parsed, log)
            for _k, _dst in (("spec", "spec"), ("qty", "qty"), ("unit", "unit"),
                             ("make_type", "make"), ("proc", "proc"),
                             ("checked", "checked"), ("conflict", "conflict")):
                st[_dst] += int(_ast.get(_k) or 0)
            log.append("[cad] ③ 技能专家（带 y=%s，%d 张图）：补 规格 %d / 数量 %d / 单位 %d / "
                       "自制外购 %d / 工序 %d 处（比对已有 %d，冲突 %d 保留①②值，拒收 %d）"
                       % (band, len(imgs_bt), _ast.get("spec", 0), _ast.get("qty", 0),
                          _ast.get("unit", 0), _ast.get("make_type", 0), _ast.get("proc", 0),
                          _ast.get("checked", 0), _ast.get("conflict", 0),
                          _ast.get("rejected", 0)))
            ctx = _band_ctx.setdefault(band, {"product": pname, "entries": [],
                                              "rules": rules, "applied": []})
            ctx["entries"].extend(ents)
            ctx["applied"].extend(_applied)

        # —— 机检 + 一轮定点修复：只修本次 VLM 填过的字段，①② 值仍不动 ——
        for band, ctx in _band_ctx.items():
            if _cancelled():
                raise InterruptedError("已取消")
            report = _EX.audit_band(products, band, ctx.get("product") or "", log) or {}
            errs = [i for i in (report.get("issues") or [])
                    if i.get("level") == "error"]
            st["skill_err"] += len(errs)
            if not (errs and skill_repair and ctx.get("applied")):
                continue
            if time.time() - t0 > float(budget_s or 0) > 0:
                log.append("[cad] ③ 定点修复：超出时间预算 → 跳过")
                continue
            # 只重问「本次真的填过值」的那几张图，避免拿别的图框上下文去修
            _refs = {_norm(a.get("ref")) for a in (ctx.get("applied") or [])}
            r_ctx = [e for e in ctx["entries"] if _norm(e.get("name")) in _refs]
            r_ctx = (r_ctx or ctx["entries"])[:max(1, int(struct_batch or 4))]
            base_prompt = _EX.build_prompt(ctx.get("product") or "", r_ctx,
                                           ctx.get("rules") or "")
            rprompt = _EX.build_repair_prompt(base_prompt, report, ctx.get("applied"))
            if not rprompt:
                continue
            r_imgs = [imgs[int(e["frame_index"])] for e in r_ctx
                      if imgs.get(int(e["frame_index"]))]
            if not r_imgs:
                continue
            try:
                if len(r_imgs) > 1:
                    rdata = _VP._call_vlm_multi(None, r_imgs, rprompt, _max_tokens=8192)
                else:
                    rdata = _VP._call_vlm(None, r_imgs[0], rprompt, _max_tokens=4096)
            except InterruptedError:
                raise
            except Exception as e:                           # noqa: BLE001
                log.append("[cad] ③ 定点修复失败（带 y=%s，不阻断）：%s: %s"
                           % (band, type(e).__name__, str(e)[:120]))
                continue
            st["struct_calls"] += 1
            st["repaired"] += 1
            _rst, _ = _EX.apply_batch(products, band, r_ctx,
                                      _EX.parse_batch(rdata, len(r_ctx)), log,
                                      repair=True)
            for _k, _dst in (("spec", "spec"), ("qty", "qty"), ("unit", "unit"),
                             ("make_type", "make"), ("proc", "proc")):
                st[_dst] += int(_rst.get(_k) or 0)
            log.append("[cad] ③ 定点修复（带 y=%s）：改 %d 处技能机检错误项"
                       % (band, sum(int(_rst.get(_k) or 0) for _k in
                                   ("spec", "qty", "unit", "make_type", "proc"))))

    if st["named"]:
        from backend.cad_frame_parts import attach_parts_to_band_products
        try:
            attach_parts_to_band_products(products, harvested, log=log)
        except Exception as e:                               # noqa: BLE001
            log.append("[cad] VLM 命名后挂行失败（不阻断）：%s: %s"
                       % (type(e).__name__, str(e)[:100]))
    st["elapsed"] = time.time() - t0
    log.append("[cad] ★ ③ 视觉读图完成：%d 张图 / %d 次调用 → 补数量 %d 处、命名 %d 个、"
               "比对已有值 %d 处（冲突 %d 处保留①②值），用时 %.1fs"
               % (st["frames"], st["calls"], st["qty"], st["named"],
                  st["checked"], st["conflict"], st["elapsed"]))
    if st["struct_frames"] or st["struct_calls"]:
        log.append("[cad] ★ ③ 技能专家读图：%d 张细节图 / %d 次调用 → 补 规格 %d、数量 %d、"
                   "单位 %d、自制外购 %d、工序 %d 处；机检 %d 错，定点修复 %d 轮"
                   % (st["struct_frames"], st["struct_calls"], st["spec"], st["qty"],
                      st["unit"], st["make"], st["proc"], st["skill_err"],
                      st["repaired"]))
    return st
