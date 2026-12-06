# -*- coding: utf-8 -*-
"""CadQuery / B-Rep 参数化重建 —— 结构化 DXF/DWG 约束 → 可校验实体 → 外观网格。

为什么新增这条链路
------------------
总装三维示意原先直接拿布局盒子去 FreeCAD `makeBox`，产出的是「看着像」的方盒集合：
没有参数化历史、没有拓扑闭合校验、也没有跟图纸尺寸的硬对账。用户要求把三维升级成
工程口径：

    ① 优先用**结构化 DXF/DWG** 当约束源（单位 / 尺寸标注 / 闭合轮廓 / 图层）；
    ② 产出 **CadQuery / B-Rep** 参数化实体（STEP 可回 CAD 编辑）；
    ③ VLM 只负责「生成 / 迭代修正代码」，产物必须过**几何约束校验**：
       尺寸、拓扑闭合、装配关联；
    ④ 从 B-Rep 派生外观网格（三角化 + 材质 PBR + 光照），供预览与下载。

三条红线（与全项目一致）
------------------------
· **不猜**：拿不到尺寸的件不建；校验不过就如实失败并回退旧链路，绝不静默改尺寸。
· **不改既有契约**：本模块纯新增；`biz_assembly_diagram` 只在布局之后调用它，
  失败回退 FreeCAD，旧字段（png/step/glb/freecad…）保持原义。
· **AI 不直接产几何**：VLM 只能写 CadQuery 脚本；脚本在独立进程里跑，
  先过 AST 白名单，再由固定 runner 做校验。校验不过的代码一律不落盘。

约束优先级（与「CAD→BOM 三条取数路径」同口径）
----------------------------------------------
    板件实测/图纸实测外形（layout） > DXF 尺寸标注/闭合轮廓（证据与对账）
    > AI 补缺（只补空） > 常规值（进深 600 等）
DXF 在这里主要做两件事：①给每个产品外形/板件尺寸做**独立证据核对**；
②记录图纸单位与图元规模，供报告追溯。没有 DXF 时降级为「仅 layout 约束」，
报告里如实标 `dxf.source=missing`，不阻断建模。
"""
import os
import re
import io
import ast
import sys
import math
import json
import time
import gzip
import shutil
import hashlib
import tempfile
import subprocess

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from common.geom_utils import poly_area as _poly_area

__all__ = [
    "build_brep", "constraints_from_layout", "extract_dxf_constraints",
    "deterministic_script", "check_code", "pbr_of", "export_pbr_glb",
    "export_appearance", "SCHEMA", "VERSION",
]

SCHEMA = "brep-constraints/v1"
VERSION = "brep-v1"

_TOL = {
    "part_mm": 1.5,       # 单件包围盒对尺寸
    "pos_mm": 2.0,        # 件中心对摆位
    "env_mm": 2.0,        # 产品外形对图纸/布局
    "volume_pct": 0.03,   # 体积对理论值（轮廓拉伸/长方体）
    "overlap_mm3": 50000.0,
}

_MIN_PART = 0.2           # 任一维 ≤0.2mm 视为退化件，不建实体（与示意图 _MIN_DIM 同口径）

# 图纸单位 → mm（DXF $INSUNITS）
_UNIT_MM = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0,
            8: 0.0254, 9: 0.001, 10: 914.4}
_UNIT_NAME = {0: "unitless", 1: "inch", 2: "foot", 4: "mm", 5: "cm", 6: "m",
              8: "microinch", 9: "micron", 10: "yard"}

_SPEC_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:mm)?\s*[*xX×]\s*(\d+(?:\.\d+)?)"
    r"(?:\s*(?:mm)?\s*[*xX×]\s*(\d+(?:\.\d+)?))?")

_DXF_CACHE = {}


# ══════════════════════════════════════════════════════════════════════
# 1. 结构化 DXF/DWG 约束源
# ══════════════════════════════════════════════════════════════════════
def _resolve_dxf(path):
    """DWG → DXF（与全项目同一条 libredwg 转换链）；已是 DXF 直接返回。"""
    p = str(path or "").strip().strip('"')
    if not p or not os.path.isfile(p):
        return "", "源图不存在"
    low = p.lower()
    if low.endswith(".dxf"):
        return p, ""
    if not low.endswith(".dwg"):
        return "", "不是 DWG/DXF 源图（%s）" % os.path.basename(p)
    try:
        from backend.cad_dxf import resolve_dxf
        q = resolve_dxf(p)
    except Exception as e:                                   # noqa: BLE001
        return "", "%s: %s" % (type(e).__name__, str(e)[:120])
    if not q or not os.path.isfile(q):
        return "", "DWG→DXF 转换失败"
    return q, ""


def _num_tokens(s):
    out = []
    for v in re.findall(r"-?\d+(?:\.\d+)?", str(s or "")):
        try:
            f = abs(float(v))
        except ValueError:
            continue
        if 1.0 <= f <= 20000.0:
            out.append(round(f, 2))
    return out


def extract_dxf_constraints(path, max_dims=400, max_outlines=300, max_specs=200):
    """从 DWG/DXF 抽结构化约束：单位、图元/图层规模、线性尺寸、规格串、闭合轮廓。

    只做**确定性读取**，不调模型。任何异常返回带 `error` 的空壳，调用方降级。
    结果按 (路径, mtime, size) 进程内缓存。
    """
    p = str(path or "").strip().strip('"')
    if not p or not os.path.isfile(p):
        return {"ok": False, "reason": "源图不存在", "path": p}
    try:
        st = os.stat(p)
        ck = (os.path.abspath(p), int(st.st_mtime), st.st_size)
    except OSError:
        ck = None
    if ck and ck in _DXF_CACHE:
        return _DXF_CACHE[ck]
    dxf, why = _resolve_dxf(p)
    if not dxf:
        out = {"ok": False, "reason": why, "path": p, "source": "dwg" if p.lower().endswith(".dwg") else "dxf"}
        if ck:
            _DXF_CACHE[ck] = out
        return out
    try:
        import ezdxf
        from collections import Counter
        doc = ezdxf.readfile(dxf)
        msp = doc.modelspace()
    except Exception as e:                                   # noqa: BLE001
        out = {"ok": False, "reason": "DXF 读取失败：%s: %s" % (type(e).__name__, str(e)[:120]),
               "path": p, "dxf": dxf}
        if ck:
            _DXF_CACHE[ck] = out
        return out

    try:
        insunits = int(doc.header.get("$INSUNITS") or 0)
    except Exception:                                        # noqa: BLE001
        insunits = 0
    scale = _UNIT_MM.get(insunits, 1.0)

    counts, layers = Counter(), Counter()
    dims, specs, outlines = [], [], []
    iter_error = ""
    try:
        for e in msp:
            t = e.dxftype()
            counts[t] += 1
            try:
                layers[str(e.dxf.layer or "")] += 1
            except Exception:                                # noqa: BLE001
                pass
            if t == "DIMENSION":
                try:
                    dt = int(e.dxf.dimtype) & 7
                except Exception:                            # noqa: BLE001
                    dt = 0
                if dt not in (0, 1, 3, 4):      # 只收线性/对齐/直径/半径（角度不是长度）
                    continue
                try:
                    m = e.get_measurement()
                except Exception:                            # noqa: BLE001
                    m = None
                vals = []
                if isinstance(m, (int, float)):
                    vals = [abs(float(m)) * scale]
                elif isinstance(m, (tuple, list)):
                    vals = [abs(float(v)) * scale for v in m if isinstance(v, (int, float))]
                for v in vals:
                    if 1.0 <= v <= 20000.0 and len(dims) < max_dims:
                        dims.append(round(v, 2))
                txt = ""
                try:
                    txt = str(e.dxf.text or "")
                except Exception:                            # noqa: BLE001
                    pass
                for v in _num_tokens(txt):
                    if len(specs) < max_specs:
                        specs.append(v)
                continue
            if t in ("TEXT", "MTEXT"):
                try:
                    if t == "MTEXT":
                        s = e.plain_text()
                    else:
                        s = str(e.dxf.text or "")
                except Exception:                            # noqa: BLE001
                    continue
                mm = _SPEC_RE.search(s or "")
                if mm and len(specs) < max_specs:
                    try:
                        triple = [float(x) * scale for x in mm.groups() if x]
                    except ValueError:
                        triple = []
                    if triple and all(1.0 <= v <= 20000.0 for v in triple):
                        specs.extend(round(v, 2) for v in triple)
                continue
            if t in ("LWPOLYLINE", "POLYLINE", "CIRCLE"):
                if len(outlines) >= max_outlines:
                    continue
                try:
                    if t == "LWPOLYLINE":
                        pts = [(float(q[0]) * scale, float(q[1]) * scale)
                               for q in e.get_points("xy")]
                        closed = bool(getattr(e, "closed", False))
                    elif t == "POLYLINE":
                        pts = [(float(v.dxf.location.x) * scale,
                                float(v.dxf.location.y) * scale) for v in e.vertices]
                        closed = bool(e.is_closed)
                    else:
                        cx, cy = float(e.dxf.center.x) * scale, float(e.dxf.center.y) * scale
                        r = float(e.dxf.radius) * scale
                        pts = [(cx - r, cy - r), (cx + r, cy + r)]
                        closed = True
                except Exception:                            # noqa: BLE001
                    continue
                if not closed or len(pts) < 2:
                    continue
                xs = [q[0] for q in pts]
                ys = [q[1] for q in pts]
                w, h = max(xs) - min(xs), max(ys) - min(ys)
                if w >= 1.0 and h >= 1.0:
                    outlines.append({"w": round(w, 2), "h": round(h, 2),
                                     "layer": str(getattr(e.dxf, "layer", "") or "")})
    except Exception as e:                                   # noqa: BLE001
        iter_error = "%s: %s" % (type(e).__name__, str(e)[:100])

    out = {
        "ok": True, "path": p, "dxf": dxf,
        "source": "dwg→dxf" if p.lower().endswith(".dwg") else "dxf",
        "units": _UNIT_NAME.get(insunits, insunits),
        "unit_scale": scale,
        "iter_error": iter_error,
        "entities": dict(counts.most_common(24)),
        "layers": [{"name": k, "n": v} for k, v in layers.most_common(40)],
        "dims": dims[:max_dims],
        "specs": specs[:max_specs],
        "outlines": outlines[:max_outlines],
    }
    if ck:
        _DXF_CACHE[ck] = out
    return out


def _dxf_pool(dxf):
    """DXF 可用的「长度证据池」：标注值 + 规格串 + 闭合轮廓的宽/高。"""
    if not isinstance(dxf, dict) or not dxf.get("ok"):
        return []
    pool = []
    pool.extend(dxf.get("dims") or [])
    pool.extend(dxf.get("specs") or [])
    for o in (dxf.get("outlines") or []):
        pool.extend([o.get("w") or 0.0, o.get("h") or 0.0])
    return [float(v) for v in pool if v]


def _match_pool(vals, pool, tol=2.0):
    """逐值在证据池里找同量级匹配（容差 max(2mm, 0.5%)）。返回 (命中数, 缺失值)。"""
    hit, miss = 0, []
    for v in vals:
        if not v:
            continue
        ok = False
        for q in pool:
            if abs(v - q) <= max(tol, 0.005 * max(abs(v), abs(q))):
                ok = True
                break
        if ok:
            hit += 1
        else:
            miss.append(round(float(v), 2))
    return hit, miss


def _dxf_checks(C, dxf):
    """把 layout 约束与 DXF 证据对账 —— 只记 ok/warn，不改尺寸、不阻断。"""
    checks = []
    if not isinstance(dxf, dict) or not dxf.get("ok"):
        checks.append({"code": "dxf.source", "level": "warn",
                       "msg": "未取得结构化 DXF/DWG 尺寸证据（%s）"
                              % ((dxf or {}).get("reason") or "源图缺失")})
        return checks
    pool = _dxf_pool(dxf)
    checks.append({"code": "dxf.source", "level": "ok",
                   "msg": "结构化源：%s · 单位 %s · 尺寸证据 %d 条"
                          % (dxf.get("source"), dxf.get("units"), len(pool)),
                   "entities": dxf.get("entities") or {}})
    for prod in C.get("products") or []:
        env = prod.get("env") or {}
        vals = [env.get(k) for k in ("W", "D", "H")]
        hit, miss = _match_pool(vals, pool)
        checks.append({
            "code": "dxf.env_match", "level": "ok" if hit >= 2 else "warn",
            "product": prod.get("code") or prod.get("name"),
            "msg": "产品外形 %s 在 DXF 尺寸里命中 %d/3%s"
                   % ("×".join("%.0f" % (v or 0) for v in vals), hit,
                      ("（未命中：%s）" % "、".join("%.1f" % v for v in miss[:3])) if miss else ""),
            "hit": hit,
        })
    vals = []
    for p in C.get("parts") or []:
        vals.extend([(p.get("size") or [0, 0, 0])[i] for i in range(3)])
    if vals:
        hit, _miss = _match_pool(vals, pool)
        ratio = hit / float(len(vals))
        checks.append({"code": "dxf.part_match",
                       "level": "ok" if ratio >= 0.5 else "warn",
                       "msg": "板件尺寸在 DXF 证据里命中 %.0f%%（%d/%d）"
                              % (ratio * 100.0, hit, len(vals)),
                       "ratio": round(ratio, 3)})
    return checks


# ══════════════════════════════════════════════════════════════════════
# 2. layout → 约束 JSON
# ══════════════════════════════════════════════════════════════════════
def _expected_volume(size, prism, tube=None):
    try:
        if isinstance(tube, dict) and str(tube.get("kind") or "") == "round":
            d = float(tube.get("d") or 0.0)
            wall = float(tube.get("wall") or 0.0)
            length = float(tube.get("length") or max(size) or 0.0)
            if d > 0 and length > 0:
                inner = d - 2.0 * wall if 0.0 < wall < d / 2.0 else 0.0
                area = math.pi / 4.0 * (d * d - inner * inner)
                return area * length
        if isinstance(prism, dict) and (prism.get("points") or []) and float(prism.get("t") or 0) > 0:
            a = _poly_area([[float(q[0]), float(q[1])] for q in prism["points"]])
            if a > 0:
                return a * float(prism["t"])
        return float(size[0]) * float(size[1]) * float(size[2])
    except Exception:                                        # noqa: BLE001
        return 0.0


def pbr_of(name, material, color):
    """材料/名称 → PBR 参数（GLB 与预览页共用一套口径）。"""
    m = ("%s %s" % (name or "", material or "")).upper()
    h = str(color or "#999999").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        rgb = [int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)]
    except Exception:                                        # noqa: BLE001
        rgb = [153, 153, 153]

    def _has(*ks):
        return any(k in m for k in ks)

    if _has("玻璃", "GLASS", "镜", "MIRROR"):
        return {"kind": "glass", "metallic": 0.0, "roughness": 0.10,
                "opacity": 0.42, "transparent": True, "rgb": rgb}
    if _has("不锈钢", "304", "316", "铝", "AL ", "金属", "STEEL", "IRON", "铁", "铜"):
        return {"kind": "metal", "metallic": 0.72, "roughness": 0.30,
                "opacity": 1.0, "transparent": False, "rgb": rgb}
    if _has("PU", "软包", "皮革", "扪皮", "布", "海绵", "棉"):
        return {"kind": "soft", "metallic": 0.0, "roughness": 0.92,
                "opacity": 1.0, "transparent": False, "rgb": rgb}
    if _has("亚克力", "PET", "UV", "烤漆", "漆"):
        return {"kind": "coated", "metallic": 0.02, "roughness": 0.28,
                "opacity": 1.0, "transparent": False, "rgb": rgb}
    return {"kind": "board", "metallic": 0.02, "roughness": 0.62,
            "opacity": 1.0, "transparent": False, "rgb": rgb}


def constraints_from_layout(boxes, spec, products, key="", dxf=None, exploded=False):
    """总装布局 → B-Rep 约束 JSON（纯数据，可落盘/复现）。

    `boxes` 沿用 `biz_assembly_diagram` 的件字段（name/size/pos/color/material/
    product/product_name/prism）；这里只做归一与产品归组，不改任何尺寸。
    """
    plist = []
    for p in (products or []):
        code = str(p.get("code") or p.get("name") or "").strip()
        env = p.get("spec") or {}
        try:
            env = {k: round(float(env.get(k) or 0.0), 3) for k in ("W", "D", "H")}
        except (TypeError, ValueError):
            env = {"W": 0.0, "D": 0.0, "H": 0.0}
        if code:
            plist.append({"code": code, "name": str(p.get("name") or code), "env": env})
    if not plist:
        plist = [{"code": "", "name": "柜体",
                  "env": {k: round(float((spec or {}).get(k) or 0.0), 3)
                          for k in ("W", "D", "H")}}]
    code_set = {q["code"] for q in plist if q["code"]}
    name_set = {q["name"] for q in plist if q["name"]}

    def _pick_product(b):
        code = str(b.get("product") or "").strip()
        if code and code in code_set:
            return code
        pn = str(b.get("product_name") or "").strip()
        if pn:
            for q in plist:
                if q["name"] == pn:
                    return q["code"] or q["name"]
        if len(plist) == 1:
            return plist[0]["code"] or plist[0]["name"]
        return code or (plist[0]["code"] or plist[0]["name"])

    parts, skipped = [], []
    for i, b in enumerate(boxes or []):
        name = str(b.get("name") or ("P%03d" % i))
        try:
            size = [round(float(v), 4) for v in (b.get("size") or [])[:3]]
            pos = [round(float(v), 4) for v in (b.get("pos") or [])[:3]]
        except (TypeError, ValueError):
            skipped.append({"i": i, "name": name, "reason": "尺寸/坐标非法"})
            continue
        if len(size) < 3 or len(pos) < 3 or min(size) <= _MIN_PART:
            skipped.append({"i": i, "name": name, "reason": "退化件（任一维≤%.1fmm）" % _MIN_PART})
            continue
        prism = b.get("prism") if isinstance(b.get("prism"), dict) else None
        if prism and len(prism.get("points") or []) >= 3 and float(prism.get("t") or 0) > 0:
            _basis = prism.get("basis")
            if _basis is not None:
                try:
                    _basis = [[round(float(q), 6) for q in bj] for bj in _basis]
                except (TypeError, ValueError):
                    _basis = None
            prism = {"points": [[round(float(q[0]), 4), round(float(q[1]), 4)]
                                for q in prism["points"]],
                     "t": round(float(prism["t"]), 4),
                     "axis": int(prism.get("axis") if prism.get("axis") is not None else 2)}
            if _basis is not None:
                prism["basis"] = _basis
        else:
            prism = None
        color = str(b.get("color") or "#999999")
        material = str(b.get("material") or "")
        # ★ 2026-11-28：圆管截面（上下铁架床的立管/床板横管/护栏）不能按方盒建，
        #   B-Rep 与 OCCT 回退都按「外圆柱 - 内圆柱」建真实空心管。
        tube = b.get("tube") if isinstance(b.get("tube"), dict) else None
        if tube:
            try:
                tube = {"kind": str(tube.get("kind") or "round"),
                        "d": round(float(tube.get("d") or 0.0), 4),
                        "wall": round(float(tube.get("wall") or 0.0), 4),
                        "axis": str(tube.get("axis") or "z").lower(),
                        "length": round(float(max(size)), 4)}
            except (TypeError, ValueError):
                tube = None
            if tube and (tube["d"] <= 0 or tube["wall"] < 0 or tube["axis"] not in ("x", "y", "z")):
                tube = None
        parts.append({
            "i": i, "name": name, "product": _pick_product(b),
            "size": size, "pos": pos, "color": color, "material": material,
            "role": ("门板" if any(k in name for k in ("门板", "门扇", "抽面", "抽屉面", "柜门"))
                     else ("背板" if "背板" in name else
                           ("侧板" if ("侧板" in name or "立板" in name) else
                            ("层板" if ("层板" in name or "搁板" in name) else "")))),
            "prism": prism,
            "tube": tube,
            "volume_mm3": round(_expected_volume(size, prism, tube), 3),
            "pbr": pbr_of(name, material, color),
        })
    for q in plist:
        q["parts"] = [p["i"] for p in parts if p["product"] == (q["code"] or q["name"])]
    return {
        "schema": SCHEMA, "version": VERSION, "key": str(key or ""),
        "units": "mm", "tolerance": dict(_TOL), "exploded": bool(exploded),
        "envelope": {k: round(float((spec or {}).get(k) or 0.0), 3) for k in ("W", "D", "H")},
        "products": plist, "parts": parts, "skipped": skipped,
        "dxf": dxf or {},
    }


# ══════════════════════════════════════════════════════════════════════
# 3. 确定性 CadQuery 脚本 + AST 白名单
# ══════════════════════════════════════════════════════════════════════
def deterministic_script(C=None):
    """由约束生成 CadQuery 脚本 —— 只做「长方体 / 轮廓拉伸 + 摆位」，不做布尔猜测。

    契约：`build(C) -> [{"i","name","product","shape"}]`；shape 是单个 Solid
    （或由多个 Solid 组成的 Compound）。坐标单位 mm，pos 是几何中心。
    """
    return r'''# -*- coding: utf-8 -*-
# 自动生成：biz_brep_build.deterministic_script
# 只使用 cq / math / json 三个全局；不读文件、不联网。
def build(C):
    out = []
    for p in C["parts"]:
        sz = [float(v) for v in p["size"]]
        pr = p.get("prism")
        tu = p.get("tube")
        sh = None
        if isinstance(tu, dict) and str(tu.get("kind") or "") == "round":
            ax = str(tu.get("axis") or "z")
            ai = {"x": 0, "y": 1, "z": 2}.get(ax, 2)
            d = float(tu.get("d") or sz[ai] or 0.0)
            wall = float(tu.get("wall") or 0.0)
            length = float(tu.get("length") or sz[ai] or 0.0)
            pos = [float(v) for v in p["pos"]]
            pnt = list(pos)
            pnt[ai] -= length / 2.0
            dv = [0.0, 0.0, 0.0]
            dv[ai] = 1.0
            if d > 0 and length > 0:
                outer = cq.Solid.makeCylinder(
                    d / 2.0, length, cq.Vector(pnt[0], pnt[1], pnt[2]),
                    cq.Vector(dv[0], dv[1], dv[2]))
                if 0.0 < wall < d / 2.0:
                    inner = cq.Solid.makeCylinder(
                        d / 2.0 - wall, length, cq.Vector(pnt[0], pnt[1], pnt[2]),
                        cq.Vector(dv[0], dv[1], dv[2]))
                    sh = outer.cut(inner)
                else:
                    sh = outer
        if sh is None and isinstance(pr, dict) and len(pr.get("points") or []) >= 3 and float(pr.get("t") or 0) > 0:
            pts = [(float(q[0]), float(q[1])) for q in pr["points"]]
            sh = cq.Workplane("XY").polyline(pts).close().extrude(float(pr["t"])).val()
            if pr.get("basis") is not None:
                # 通用棱柱：用 basis（列向量 b0,b1,b2）把局部 (x,y,z) 旋到任意朝向
                bm = pr["basis"]
                mat = cq.Matrix([
                    [float(bm[0][0]), float(bm[1][0]), float(bm[2][0]), 0.0],
                    [float(bm[0][1]), float(bm[1][1]), float(bm[2][1]), 0.0],
                    [float(bm[0][2]), float(bm[1][2]), float(bm[2][2]), 0.0],
                    [0.0, 0.0, 0.0, 1.0]])
                sh = sh.transformGeometry(mat)
            else:
                ax = int(pr.get("axis") if pr.get("axis") is not None else 2)
                if ax == 1:
                    sh = sh.rotate(cq.Vector(0, 0, 0), cq.Vector(1, 0, 0), 90)
                elif ax == 0:
                    # axis=0：面内点是 (Y,Z)、厚度沿 X。旧 rotateY(-90) 把 Y/Z 对调
                    # （与 _prism_mesh 的 120° 循环置换口径不一致），改为 (x,y,z)→(z,x,y)。
                    sh = sh.transformGeometry(cq.Matrix([
                        [0.0, 0.0, 1.0, 0.0],
                        [1.0, 0.0, 0.0, 0.0],
                        [0.0, 1.0, 0.0, 0.0],
                        [0.0, 0.0, 0.0, 1.0]]))
        if sh is None:
            sh = cq.Workplane("XY").box(sz[0], sz[1], sz[2], centered=False).val()
        bb = sh.BoundingBox()
        pos = [float(v) for v in p["pos"]]
        sh = sh.translate((pos[0] - (bb.xmin + bb.xmax) / 2.0,
                           pos[1] - (bb.ymin + bb.ymax) / 2.0,
                           pos[2] - (bb.zmin + bb.zmax) / 2.0))
        out.append({"i": p["i"], "name": p["name"],
                    "product": p.get("product") or "", "shape": sh})
    return out
'''


_BANNED_NAMES = {
    "__import__", "open", "eval", "exec", "compile", "getattr", "setattr",
    "delattr", "globals", "locals", "vars", "dir", "input", "help",
    "breakpoint", "memoryview", "type", "object", "super", "builtins",
    "os", "sys", "subprocess", "socket", "pathlib", "shutil", "ctypes",
    "importlib", "pickle", "marshal", "requests", "urllib",
}


def check_code(src, max_bytes=200000, max_nodes=20000):
    """VLM/生成代码的静态闸门：只允许纯计算 + CadQuery 调用。

    这不是强安全边界（Python 沙箱本身不可靠），但能挡掉导入、文件/网络、
    内省逃逸与 dunder；真正兜底的是「独立进程 + 超时 + 产物必须过几何校验」。
    """
    if not isinstance(src, str) or not src.strip():
        return False, "代码为空"
    if len(src.encode("utf-8")) > max_bytes:
        return False, "代码过长（>%dKB）" % (max_bytes // 1000)
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return False, "语法错误：%s（第 %s 行）" % (e.msg, e.lineno)
    n = 0
    for node in ast.walk(tree):
        n += 1
        if n > max_nodes:
            return False, "代码节点过多（>%d）" % max_nodes
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return False, "禁止 import（第 %d 行）" % getattr(node, "lineno", 0)
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            return False, "禁止 global/nonlocal（第 %d 行）" % getattr(node, "lineno", 0)
        if isinstance(node, (ast.ClassDef, ast.AsyncFunctionDef, ast.Await, ast.YieldFrom)):
            return False, "不支持 %s（第 %d 行）" % (type(node).__name__, getattr(node, "lineno", 0))
        if isinstance(node, ast.Name) and node.id in _BANNED_NAMES:
            return False, "禁止使用 %s（第 %d 行）" % (node.id, getattr(node, "lineno", 0))
        if isinstance(node, ast.Attribute) and str(node.attr).startswith("_"):
            return False, "禁止访问下划线属性 %s（第 %d 行）" % (node.attr, getattr(node, "lineno", 0))
    return True, ""


# ══════════════════════════════════════════════════════════════════════
# 4. 固定 runner（独立进程 · 执行 → 校验 → 导出）
# ══════════════════════════════════════════════════════════════════════
_RUNNER = r'''# -*- coding: utf-8 -*-
"""B-Rep 固定 runner：exec 模型脚本 → 几何校验 → STEP/STL/网格。

模型脚本只提供 build(C)；校验/导出逻辑全部在这里，模型代码改不了。
"""
import os, sys, json, math, traceback
import cadquery as cq

WD = sys.argv[1]
TOL_DEFAULT = {"part_mm": 1.5, "pos_mm": 2.0, "env_mm": 2.0,
               "volume_pct": 0.03, "overlap_mm3": 50000.0}

def load(name):
    with open(os.path.join(WD, name), "r", encoding="utf-8") as f:
        return f.read()

C = json.loads(load("constraints.json"))
CODE = load("model.py")
TOL = dict(TOL_DEFAULT)
TOL.update(C.get("tolerance") or {})
checks = []

def add(code, level, msg, **kw):
    d = {"code": code, "level": level, "msg": msg}
    d.update(kw)
    checks.append(d)

def bbox_of(shapes):
    xs, ys, zs = [], [], []
    for s in shapes:
        b = s.BoundingBox()
        xs += [b.xmin, b.xmax]; ys += [b.ymin, b.ymax]; zs += [b.zmin, b.zmax]
    if not xs:
        return None
    return [min(xs), min(ys), min(zs), max(xs), max(ys), max(zs)]

def overlap_vol(a, b):
    if not a or not b:
        return 0.0
    dx = min(a[3], b[3]) - max(a[0], b[0])
    dy = min(a[4], b[4]) - max(a[1], b[1])
    dz = min(a[5], b[5]) - max(a[2], b[2])
    if dx <= 0 or dy <= 0 or dz <= 0:
        return 0.0
    return dx * dy * dz

def close_enough(a, b, tol):
    try:
        return abs(float(a) - float(b)) <= max(tol, 0.005 * max(abs(float(a)), abs(float(b))))
    except Exception:
        return False

def solid_counts(sh):
    t = sh.ShapeType()
    if t == "Solid":
        return [sh]
    if t == "Compound":
        return list(sh.Solids())
    return []

# ---------- exec ----------
G = {"__builtins__": {
        "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
        "enumerate": enumerate, "filter": filter, "float": float, "int": int,
        "isinstance": isinstance, "len": len, "list": list, "map": map,
        "max": max, "min": min, "range": range, "round": round, "set": set,
        "sorted": sorted, "str": str, "sum": sum, "tuple": tuple, "zip": zip,
        "Exception": Exception, "ValueError": ValueError, "TypeError": TypeError,
        "KeyError": KeyError, "IndexError": IndexError, "ZeroDivisionError": ZeroDivisionError,
    },
    "cq": cq, "cadquery": cq, "math": math, "json": json}
built = []
try:
    exec(compile(CODE, "model.py", "exec"), G)
    fn = G.get("build")
    if not callable(fn):
        raise RuntimeError("模型脚本未定义 build(C)")
    built = fn(C) or []
except Exception as e:
    tb = traceback.format_exc(limit=6)
    add("exec.crash", "error", "%s: %s" % (type(e).__name__, str(e)[:300]), traceback=tb[-1600:])
    built = []

# ---------- 逐件校验 ----------
parts = C.get("parts") or []
by_i, ordered = {}, []
for it in built:
    if not isinstance(it, dict) or "shape" not in it:
        continue
    try:
        k = int(it.get("i"))
    except (TypeError, ValueError):
        k = None
    if k is not None:
        by_i[k] = it
    else:
        ordered.append(it)

shape_of, mesh = {}, []
for idx, p in enumerate(parts):
    it = by_i.get(p["i"])
    if it is None and idx < len(ordered):
        it = ordered[idx]
    if it is None:
        add("assembly.missing", "error", "缺件：%s" % p["name"], part=p["name"])
        continue
    sh = it.get("shape")
    if sh is None:
        add("topology.none", "error", "件无实体：%s" % p["name"], part=p["name"])
        continue
    solids = solid_counts(sh)
    if not solids:
        add("topology.not_solid", "error", "不是三维实体：%s（%s）"
            % (p["name"], getattr(sh, "ShapeType", lambda: "?")()), part=p["name"])
        continue
    if len(solids) != 1:
        add("topology.solid_count", "warn", "%s 含 %d 个实体（按装配体接受）"
            % (p["name"], len(solids)), part=p["name"], n=len(solids))
    vol = 0.0
    for si, s in enumerate(solids):
        if not s.isValid():
            add("topology.valid", "error", "实体无效：%s#%d" % (p["name"], si), part=p["name"])
        shells = s.Shells()
        if not shells or any(not sh2.Closed() for sh2 in shells):
            add("topology.closed", "error", "壳未闭合：%s#%d" % (p["name"], si), part=p["name"])
        try:
            vol += float(s.Volume())
        except Exception:
            add("topology.volume", "error", "体积不可读：%s#%d" % (p["name"], si), part=p["name"])
    bb = bbox_of(solids)
    if not bb:
        add("dimensions.part.size", "error", "包围盒为空：%s" % p["name"], part=p["name"])
        continue
    size = [bb[3] - bb[0], bb[4] - bb[1], bb[5] - bb[2]]
    for ax, nm in enumerate(("宽", "深", "高")):
        if not close_enough(size[ax], p["size"][ax], TOL["part_mm"]):
            add("dimensions.part.size", "error",
                "%s %s不符：期望 %.1f 实际 %.1f" % (p["name"], nm, p["size"][ax], size[ax]),
                part=p["name"], axis=ax, expected=p["size"][ax], actual=round(size[ax], 2))
    ctr = [(bb[0] + bb[3]) / 2.0, (bb[1] + bb[4]) / 2.0, (bb[2] + bb[5]) / 2.0]
    for ax in range(3):
        if not close_enough(ctr[ax], p["pos"][ax], TOL["pos_mm"]):
            add("assembly.position", "error",
                "%s 中心偏移：轴%d 期望 %.1f 实际 %.1f"
                % (p["name"], ax, p["pos"][ax], ctr[ax]), part=p["name"], axis=ax)
    exp_v = float(p.get("volume_mm3") or 0)
    if exp_v > 0 and abs(vol - exp_v) / exp_v > TOL["volume_pct"]:
        add("dimensions.part.volume", "warn",
            "%s 体积偏差 %.1f%%（期望 %.0f 实际 %.0f）"
            % (p["name"], (vol - exp_v) / exp_v * 100.0, exp_v, vol), part=p["name"])
    shape_of[p["i"]] = {"p": p, "bb": bb, "vol": vol, "solid": solids[0]}
    try:
        vs, fs = solids[0].tessellate(0.45, 0.30)
        mesh.append({
            "i": p["i"], "name": p["name"], "product": p.get("product") or "",
            "color": p.get("color") or "#999999", "material": p.get("material") or "",
            "pbr": p.get("pbr") or {},
            "vertices": [[round(v.x, 3), round(v.y, 3), round(v.z, 3)] for v in vs],
            "faces": [list(f) for f in fs],
        })
    except Exception as e:
        add("mesh.tessellate", "warn", "%s 三角化失败：%s" % (p["name"], type(e).__name__),
            part=p["name"])

# ---------- 产品外形 / 装配关联 ----------
props = []
prod_bb = {}
for prod in C.get("products") or []:
    code = prod.get("code") or prod.get("name") or ""
    idxs = [i for i in (prod.get("parts") or []) if i in shape_of]
    bbs = [shape_of[i]["bb"] for i in idxs]
    if bbs:
        bb = [min(b[0] for b in bbs), min(b[1] for b in bbs), min(b[2] for b in bbs),
              max(b[3] for b in bbs), max(b[4] for b in bbs), max(b[5] for b in bbs)]
        prod_bb[code] = bb
        env = prod.get("env") or {}
        actual = {"W": bb[3] - bb[0], "D": bb[4] - bb[1], "H": bb[5] - bb[2]}
        if not C.get("exploded"):
            for k in ("W", "D", "H"):
                if env.get(k) and not close_enough(actual[k], env[k], TOL["env_mm"]):
                    add("dimensions.product.env", "error",
                        "%s 外形 %s 不符：期望 %.1f 实际 %.1f"
                        % (prod.get("name") or code, k, env[k], actual[k]),
                        product=code, axis=k, expected=env[k], actual=round(actual[k], 2))
        props.append({"code": code, "name": prod.get("name") or code,
                      "parts": len(idxs), "size": {k: round(v, 2) for k, v in actual.items()}})
    else:
        add("assembly.empty_product", "error", "产品无有效实体：%s" % (prod.get("name") or code),
            product=code)

if not C.get("exploded"):
    for bi, a in enumerate(prod_bb.values()):
        for b in list(prod_bb.values())[bi + 1:]:
            ov = overlap_vol(a, b)
            if ov > TOL["overlap_mm3"]:
                add("assembly.product_overlap", "error",
                    "产品包围盒互相穿插 %.0f mm³" % ov, overlap_mm3=round(ov, 2))

# 同产品内的深度重叠：只报 warn（抽屉/门板正常贴合，包围盒可能少量相交）
keys = list(shape_of.keys())
for ii in range(len(keys)):
    a = shape_of[keys[ii]]
    for jj in range(ii + 1, len(keys)):
        b = shape_of[keys[jj]]
        if a["p"].get("product") != b["p"].get("product"):
            continue
        ov = overlap_vol(a["bb"], b["bb"])
        if ov > TOL["overlap_mm3"] and ov > 0.85 * min(a["vol"], b["vol"]):
            add("assembly.deep_overlap", "warn",
                "%s 与 %s 包围盒深度重叠 %.0f mm³"
                % (a["p"]["name"], b["p"]["name"], ov),
                parts=[a["p"]["name"], b["p"]["name"]])

# 门板/抽面必须有柜体宿主（不阻断，仅提示装配关系可疑）
for prod in props:
    code = prod["code"]
    names = [shape_of[i]["p"]["name"] for i in (next(
        (q.get("parts") or [] for q in (C.get("products") or [])
         if (q.get("code") or q.get("name")) == code), [])) if i in shape_of]
    if any(("门" in n or "抽面" in n or "抽屉面" in n) for n in names) and \
       not any(("侧板" in n or "顶板" in n or "底板" in n or "背板" in n or "立板" in n
                or "柜体" in n) for n in names):
        add("assembly.door_host", "warn", "%s 有门/抽面但没有柜体宿主件" % code, product=code)

# ---------- 导出 ----------
step_path = os.path.join(WD, "out.step")
stl_path = os.path.join(WD, "out.stl")
sx = [shape_of[i]["solid"] for i in shape_of]
try:
    asm = cq.Assembly(name="ASM")
    for i in sorted(shape_of):
        p = shape_of[i]["p"]
        asm.add(shape_of[i]["solid"], name="P%03d" % p["i"],
                color=cq.Color(p.get("color") or "#999999"))
    asm.export(step_path)
except Exception as e:
    add("export.step.colors", "warn", "带色 STEP 导出失败，回退纯实体：%s" % type(e).__name__)
    try:
        cq.exporters.export(cq.Compound.makeCompound(sx), step_path)
    except Exception as e2:
        add("export.step", "error", "STEP 导出失败：%s: %s" % (type(e2).__name__, str(e2)[:200]))
try:
    cq.exporters.export(cq.Compound.makeCompound(sx), stl_path)
except Exception as e:
    add("export.stl", "error", "STL 导出失败：%s: %s" % (type(e).__name__, str(e)[:200]))

with open(os.path.join(WD, "mesh.json"), "w", encoding="utf-8") as f:
    json.dump({"parts": mesh}, f, ensure_ascii=False, separators=(",", ":"))

def gate(prefix):
    return not any(c["level"] == "error" and c["code"].startswith(prefix) for c in checks)

errs = [c for c in checks if c["level"] == "error"]
warns = [c for c in checks if c["level"] == "warn"]
report = {
    "ok": not errs,
    "gates": {"dimensions": gate("dimensions."),
              "topology": gate("topology."),
              "assembly": gate("assembly."),
              "export": gate("export.")},
    "counts": {"parts": len(parts), "solids": len(shape_of), "mesh": len(mesh),
               "error": len(errs), "warn": len(warns)},
    "products": props,
    "checks": checks[:400],
    "exploded": bool(C.get("exploded")),
}
with open(os.path.join(WD, "validation.json"), "w", encoding="utf-8") as f:
    json.dump(report, f, ensure_ascii=False, indent=1)
print("===BREPJSON===" + json.dumps({
    "ok": report["ok"], "gates": report["gates"], "counts": report["counts"],
    "step": os.path.isfile(step_path), "stl": os.path.isfile(stl_path),
}, ensure_ascii=False) + "===END===")
'''


def _runner_path():
    raw = _RUNNER.encode("utf-8")
    h = hashlib.sha1(raw + VERSION.encode("utf-8")).hexdigest()[:12]
    p = os.path.join(tempfile.gettempdir(), "brep_runner_%s.py" % h)
    if not os.path.isfile(p):
        tmp = "%s.%d.tmp" % (p, os.getpid())
        with io.open(tmp, "w", encoding="utf-8") as f:
            f.write(_RUNNER)
        try:
            os.replace(tmp, p)
        except OSError:
            p = tmp
    return p


def _kill(pr):
    try:
        pr.kill()
        pr.wait(timeout=5)
    except Exception:                                        # noqa: BLE001
        pass


def _run_model(code, C, timeout=180, cancel=None, log=None, tag=""):
    """独立进程跑模型代码 → 校验 → 导出；返回 report/mesh/文件路径。

    无论成功失败都返回 `workdir`，`_cleanup` 据此删临时目录（旧写法只在
    step 存在时才找得到目录，构造约束前后崩溃会漏目录）。"""
    log = log or (lambda *_: None)
    ok, why = check_code(code)
    if not ok:
        return {"ok": False, "reason": "代码闸门拒绝：%s" % why, "report": None, "mesh": []}
    wd = tempfile.mkdtemp(prefix="brep_%s_" % (tag or "model"))
    t0 = time.time()
    try:
        with io.open(os.path.join(wd, "model.py"), "w", encoding="utf-8") as f:
            f.write(code)
        with io.open(os.path.join(wd, "constraints.json"), "w", encoding="utf-8") as f:
            json.dump(C, f, ensure_ascii=False)
        if getattr(sys, "frozen", False):
            # 冻结 exe 内没有独立 Python：重新启动本 exe 的 runner worker，
            # 由父进程保留超时/取消能力，避免临时脚本阻塞 Web 服务进程。
            from frontend.runner_exec import run_script_isolated
            if cancel is not None and cancel.is_set():
                return {"ok": False, "reason": "用户取消", "report": None,
                        "mesh": [], "workdir": wd}
            text, _rc = run_script_isolated(_runner_path(), [wd], cwd=HERE,
                                            timeout=timeout, cancel=cancel)
            if _rc == 125:
                return {"ok": False, "reason": "用户取消", "report": None,
                        "mesh": [], "workdir": wd}
            if _rc == 124:
                return {"ok": False, "reason": "B-Rep 校验超时（%.0fs）" % timeout,
                        "report": None, "mesh": [], "workdir": wd}
        else:
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env.pop("PYTHONPATH", None)
            pr = subprocess.Popen(
                [sys.executable or "python", _runner_path(), wd],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=HERE, env=env)
            out = b""
            while True:
                if cancel is not None and cancel.is_set():
                    _kill(pr)
                    return {"ok": False, "reason": "用户取消", "report": None,
                            "mesh": [], "workdir": wd}
                if pr.poll() is not None:
                    out = pr.stdout.read() if pr.stdout else b""
                    break
                if time.time() - t0 > timeout:
                    _kill(pr)
                    return {"ok": False, "reason": "B-Rep 校验超时（%.0fs）" % timeout,
                            "report": None, "mesh": [], "workdir": wd}
                time.sleep(0.15)
            text = (out or b"").decode("utf-8", "replace")
        vp = os.path.join(wd, "validation.json")
        report = None
        if os.path.isfile(vp):
            try:
                with io.open(vp, "r", encoding="utf-8") as f:
                    report = json.load(f)
            except Exception:                                # noqa: BLE001
                report = None
        mesh = []
        mp = os.path.join(wd, "mesh.json")
        if os.path.isfile(mp):
            try:
                with io.open(mp, "r", encoding="utf-8") as f:
                    mesh = (json.load(f) or {}).get("parts") or []
            except Exception:                                # noqa: BLE001
                mesh = []
        if report is None:
            tail = "\n".join(text.strip().splitlines()[-8:])
            return {"ok": False, "reason": "校验器未产出报告：%s" % (tail[:600] or "无输出"),
                    "report": None, "mesh": mesh, "workdir": wd,
                    "stdout": text[-2000:]}
        return {
            "ok": bool(report.get("ok")),
            "reason": "" if report.get("ok") else next(
                (c.get("msg") for c in (report.get("checks") or [])
                 if c.get("level") == "error"), "几何校验未通过"),
            "report": report, "mesh": mesh, "workdir": wd,
            "step": os.path.join(wd, "out.step"),
            "stl": os.path.join(wd, "out.stl"),
            "secs": round(time.time() - t0, 2),
            "stdout": text[-2000:],
        }
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "reason": "执行器异常：%s: %s" % (type(e).__name__, e),
                "report": None, "mesh": [], "workdir": wd}


def _cleanup(res):
    wd = str((res or {}).get("workdir") or "")
    if wd and os.path.isdir(wd) and os.path.basename(wd).startswith("brep_"):
        shutil.rmtree(wd, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════
# 5. VLM：生成 / 迭代修正代码（只在需要时调用）
# ══════════════════════════════════════════════════════════════════════
_VLM_SYS = """你是资深 CAD 参数化工程师。请只输出一个 Python 代码块，内容必须定义：

def build(C):
    # C 是约束 JSON；C["parts"] 每项含 i/name/size[pos]/prism
    # 返回 [{"i": 件号, "name": 名称, "product": 产品, "shape": cadquery 实体}]
    ...

硬性要求：
1) 只使用全局 cq（= cadquery）、math、json；不要 import、不要读写文件、不要联网。
2) 单位 mm；pos 是几何中心；长方体用 cq.Workplane("XY").box(w,d,h,centered=False)，
   带 prism 的件按 points 在 XY 拉伸 t，再按 axis 旋转（1 绕 X +90°，0 绕 Y -90°）。
3) 必须返回 C["parts"] 中每一件，件号 i 原样带回；不许增件、不许改尺寸。
4) 不要输出解释，只输出代码块。"""


def _vlm_config(model_hint=""):
    """读「配置」页同源的 VLM 配置；返回 (cfg, err)。**绝不打印 key**。"""
    vlm = {}
    try:
        ov = os.path.join(HERE, "config_overlay.json")
        if os.path.isfile(ov):
            with io.open(ov, "r", encoding="utf-8") as f:
                vlm = ((json.load(f) or {}).get("vlm") or {})
    except Exception:                                        # noqa: BLE001
        vlm = {}
    if model_hint:
        try:
            from common import db_common as _D
            from sqlalchemy import text as _t
            eng = _D.engine()
            with eng.connect() as c:
                rows = c.execute(_t(
                    "SELECT model,base_url,api_key,api_key_env FROM vlm_model_config "
                    "WHERE model=:m OR CAST(id AS NVARCHAR(40))=:m"), {"m": str(model_hint)}
                ).mappings().all()
            if rows:
                r = rows[0]
                vlm = {"model": r["model"], "base_url": r["base_url"],
                       "api_key": r["api_key"], "api_key_env": r["api_key_env"]}
        except Exception:                                    # noqa: BLE001
            pass
    key = os.getenv(vlm.get("api_key_env") or "") if vlm.get("api_key_env") else ""
    key = key or str(vlm.get("api_key") or "")
    base = str(vlm.get("base_url") or "").strip()
    model = str(vlm.get("model") or "").strip()
    if not (key and base and model):
        return None, "未配置 VLM（base_url / model / api_key）"
    cfg = dict(vlm)
    cfg.update({"api_key": key, "base_url": base, "model": model,
                "temperature": 0.0, "enable_thinking": False})
    return cfg, ""


def _vlm_code(cfg, C, errors=None, current="", timeout=180, cancel=None):
    """让 VLM 生成/修正 CadQuery 脚本；返回 (code, err)。"""
    brief = {
        "key": C.get("key"), "units": C.get("units"),
        "products": [{"code": p.get("code"), "name": p.get("name"), "env": p.get("env")}
                     for p in (C.get("products") or [])],
        "parts": [{"i": p.get("i"), "name": p.get("name"), "size": p.get("size"),
                   "pos": p.get("pos"), "prism": p.get("prism")}
                  for p in (C.get("parts") or [])],
    }
    content = "约束 JSON：\n" + json.dumps(brief, ensure_ascii=False)
    if current:
        content += "\n\n上一版代码：\n```python\n" + current + "\n```"
    if errors:
        content += "\n\n校验器报错（只修为这些，别改尺寸）：\n" + \
                   json.dumps(errors[:12], ensure_ascii=False)
    try:
        from common.vlm_client import chat as vlm_chat
        payload = vlm_chat(cfg, [{"role": "system", "content": _VLM_SYS},
                                 {"role": "user", "content": content}],
                           timeout=timeout, max_tokens=8192, retries=2,
                           temperature=0.0, cancel_event=cancel)
        msg = ((payload or {}).get("choices") or [{}])[0].get("message") or {}
        text = str(msg.get("content") or "")
    except Exception as e:                                   # noqa: BLE001
        return "", "%s: %s" % (type(e).__name__, str(e)[:200])
    m = re.search(r"```(?:python)?\s*(.*?)```", text, re.S)
    code = (m.group(1) if m else text).strip()
    if not code:
        return "", "VLM 未返回代码"
    # 去掉可能自带的 import（白名单禁止 import）
    code = re.sub(r"(?m)^\s*(?:import|from)\s+cadquery.*$", "", code)
    code = re.sub(r"(?m)^\s*(?:import|from)\s+.*$", "", code)
    return code.strip() + "\n", ""


# ══════════════════════════════════════════════════════════════════════
# 6. 外观网格（B-Rep 三角化 → PBR GLB / 预览）
# ══════════════════════════════════════════════════════════════════════
def export_pbr_glb(mesh_parts, out_path, quant_step=0.05):
    """三角化网格 → 带 PBR 材质/节点名的 GLB（与 STEP 同一份几何）。"""
    import numpy as np
    import trimesh
    from trimesh.visual.material import PBRMaterial
    import trimesh.visual as _tv

    scene = trimesh.Scene()
    n = 0
    for m in (mesh_parts or []):
        vs = np.asarray(m.get("vertices") or [], dtype=float)
        fs = np.asarray(m.get("faces") or [], dtype=int)
        if len(vs) < 3 or len(fs) < 1:
            continue
        if quant_step > 0:
            vs = np.round(vs / quant_step) * quant_step
        tm = trimesh.Trimesh(vertices=vs, faces=fs, process=False)
        pbr = m.get("pbr") or {}
        rgb = pbr.get("rgb") or [153, 153, 153]
        alpha = int(round(255 * float(pbr.get("opacity") if pbr.get("opacity") is not None else 1.0)))
        mat = PBRMaterial(
            name=str(pbr.get("kind") or "board"),
            baseColorFactor=[int(rgb[0]), int(rgb[1]), int(rgb[2]), max(0, min(255, alpha))],
            metallicFactor=float(pbr.get("metallic") if pbr.get("metallic") is not None else 0.02),
            roughnessFactor=float(pbr.get("roughness") if pbr.get("roughness") is not None else 0.62),
            doubleSided=True,
            alphaMode=("BLEND" if alpha < 250 else "OPAQUE"),
        )
        tm.visual = _tv.TextureVisuals(material=mat)
        scene.add_geometry(tm, node_name="%02d_%s" % (int(m.get("i") or n), m.get("name") or "part"),
                           geom_name="geo_%02d" % n)
        n += 1
    if not n:
        raise RuntimeError("无可导出的三角化网格")
    scene.export(out_path)
    return {"nodes": n, "bytes": os.path.getsize(out_path)}


def _pbr_parts(boxes, mesh_parts):
    """把 PBR 参数挂回原 parts（预览页按件取 roughness/metalness/opacity）。"""
    by_i = {int(m.get("i")): (m.get("pbr") or {}) for m in (mesh_parts or [])}
    out = []
    for i, b in enumerate(boxes or []):
        p = dict(b)
        pbr = by_i.get(i)
        if not pbr:
            pbr = pbr_of(p.get("name"), p.get("material"), p.get("color"))
        p["roughness"] = pbr.get("roughness", 0.62)
        p["metalness"] = pbr.get("metallic", 0.02)
        p["opacity"] = pbr.get("opacity", 1.0)
        p["transparent"] = bool(pbr.get("transparent"))
        out.append(p)
    return out


def export_appearance(mesh_parts, boxes, spec, base, force=False, log=None, preview=None):
    """导出外观：PBR GLB + 预览 HTML（复用既有 three.js 模板）。

    preview: {"name","title","source_pdf"} —— 让预览页标题与总装示意图一致。"""
    log = log or (lambda *_: None)
    preview = preview or {}
    glb, html = base + ".glb", base + ".html"
    info = {}
    try:
        from frontend.biz_assembly_diagram import _fresh
    except Exception:                                        # noqa: BLE001
        _fresh = lambda p, s="": os.path.isfile(p) and os.path.getsize(p) > 128  # noqa: E731
    try:
        if force or not _fresh(glb):
            info = export_pbr_glb(mesh_parts, glb)
            try:
                with open(glb, "rb") as f:
                    raw = f.read()
                with gzip.open(glb + ".gz", "wb") as f:
                    f.write(raw)
                info["gz_bytes"] = os.path.getsize(glb + ".gz")
            except Exception:                                # noqa: BLE001
                pass
        if force or not _fresh(html):
            from frontend.biz_3d_reconstruct import 生成预览HTML
            parts = _pbr_parts(boxes, mesh_parts)
            name = str(preview.get("name") or "B-Rep 装配模型")
            生成预览HTML({"spec": spec, "parts": parts,
                       "name": name, "source_pdf": preview.get("source_pdf") or "",
                       # ★ 2026-11-24：尺寸来源如实透传（BOM 确认尺寸 / 图纸实测）
                       "dims_basis": preview.get("dims_basis") or "",
                       # 结构图五金（示意图传入）：预览页侧栏照样列得出数量
                       "hardware": preview.get("hardware") or []},
                      html, title=str(preview.get("title") or name))
        return {"ok": True, "glb": glb, "html": html, "mesh": info}
    except Exception as e:                                   # noqa: BLE001
        log("⚠ 外观网格导出失败：%s: %s" % (type(e).__name__, str(e)[:160]))
        return {"ok": False, "glb": "", "html": "", "reason": str(e)[:200]}


# ══════════════════════════════════════════════════════════════════════
# 7. 编排：约束 → 代码（确定性/VLM）→ 校验 → 落盘
# ══════════════════════════════════════════════════════════════════════
def _brep_meta_path(base):
    return base + ".brep.json"


def load_brep_meta(base):
    p = _brep_meta_path(base)
    if not os.path.isfile(p):
        return None
    try:
        with io.open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:                                        # noqa: BLE001
        return None


def layout_signature(boxes, spec=None, products=None, key=""):
    """当前布局指纹：BOM 尺寸/位置/产品包络一变，旧 B-Rep/GLB/HTML 就不能复用。

    2026-11-25 用户实报「3D 尺寸被 AI 改了」：B-Rep 旧缓存只看 step/stl 是否存在，
    BOM 重解析后 07背板等尺寸/件数发生变化（曾出现 490→1464、22→20），PNG 已按新
    布局重画，但交互三维 GLB/HTML 还加载旧模型，清单里仍是旧尺寸。这里把布局指纹
    写进 brep.json，复用前比对。
    """
    payload = {"key": key or "", "spec": spec or {}, "products": products or [],
               "boxes": boxes or []}
    try:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:                                        # noqa: BLE001
        raw = repr(payload)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _reuse(base, force=False, sig="", log=None):
    meta = load_brep_meta(base)
    if force or not meta:
        return None
    if not meta.get("ok"):
        return None
    if sig and meta.get("layout_sig") != sig:
        if log:
            log("♻ B-Rep 缓存与当前 BOM 尺寸不一致（%s ≠ %s），按当前布局重建"
                % (str(meta.get("layout_sig") or "旧版无指纹")[:12], str(sig)[:12]))
        return None
    if not (os.path.isfile(meta.get("step") or "") and os.path.isfile(meta.get("stl") or "")):
        return None
    return meta


def build_brep(boxes, spec, products, base, key="", dxf_path="", vlm="repair",
               model=None, force=False, timeout=180, cancel=None, log=None,
               progress=None, exploded=False, preview=None):
    """总装布局 → B-Rep。返回 {ok, step, stl, glb, html, report, engine, secs, reason}。

    vlm: "off" 只用确定性脚本；"repair" 校验失败时才请 VLM 修；"first" 先让 VLM 写。
    """
    log = log or (lambda *_: None)
    progress = progress or (lambda *a, **k: None)
    layout_sig = layout_signature(boxes, spec, products, key=key)
    if not force:
        old = _reuse(base, sig=layout_sig, log=log)
        if old:
            log("♻ B-Rep 模型已存在，直接复用（%.2fs）" % float(old.get("secs") or 0))
            return dict(old, cached=True)
    t0 = time.time()
    dxf = extract_dxf_constraints(dxf_path) if dxf_path else {
        "ok": False, "reason": "该记录没有可用的 DWG/DXF 源图"}
    C = constraints_from_layout(boxes, spec, products, key=key, dxf=dxf, exploded=exploded)
    if not C.get("parts"):
        return {"ok": False, "reason": "没有可建模的板件", "report": None}
    if C.get("skipped"):
        log("⚠ B-Rep 跳过 %d 个退化件（任一维≤%.1fmm）：%s"
            % (len(C["skipped"]), _MIN_PART,
               "、".join(s["name"] for s in C["skipped"][:5])))

    code = deterministic_script(C)
    mode = "确定性脚本"
    if vlm == "first":
        cfg, err = _vlm_config(model or "")
        if cfg:
            progress(46, "VLM 生成 CadQuery 代码")
            vc, verr = _vlm_code(cfg, C, timeout=timeout, cancel=cancel)
            if vc:
                code, mode = vc, "VLM 生成"
            else:
                log("⚠ VLM 生成失败：%s（改用确定性脚本）" % verr)
        else:
            log("⚠ %s（改用确定性脚本）" % err)
    progress(48, "CadQuery 建模 + 几何校验（%s）" % mode)
    res = _run_model(code, C, timeout=timeout, cancel=cancel, log=log, tag="det")
    rounds = 0
    max_rounds = 1 if vlm == "repair" else (2 if vlm == "first" else 0)
    while (not res.get("ok")) and rounds < max_rounds and not (
            cancel is not None and cancel.is_set()):
        cfg, err = _vlm_config(model or "")
        if not cfg:
            if rounds == 0:
                log("⚠ B-Rep 校验未通过，但 %s → 不做 VLM 修正" % err)
            break
        errs = (res.get("report") or {}).get("checks") or []
        errs = [c for c in errs if c.get("level") == "error"]
        rounds += 1
        progress(50, "VLM 迭代修正代码（第 %d 轮）" % rounds)
        vc, verr = _vlm_code(cfg, C, errors=errs, current=code,
                             timeout=timeout, cancel=cancel)
        if not vc:
            log("⚠ VLM 修正未返回代码：%s" % verr)
            break
        code, mode = vc, "VLM 修正"
        res = _run_model(code, C, timeout=timeout, cancel=cancel, log=log,
                         tag="vlm%d" % rounds)

    report = res.get("report") or {}
    if not res.get("ok"):
        _cleanup(res)
        reason = res.get("reason") or "B-Rep 校验未通过"
        gates = report.get("gates") or {}
        fa = [k for k, v in gates.items() if not v]
        if fa:
            reason += "（未通过闸门：%s）" % "、".join(fa)
        log("⚠ B-Rep 未通过：%s" % reason)
        return {"ok": False, "reason": reason, "report": report,
                "engine": "cadquery-brep", "mode": mode, "secs": round(time.time() - t0, 2)}

    # 校验通过才落盘（临时文件 → 正式路径）
    step, stl = base + ".step", base + ".stl"
    try:
        shutil.move(res["step"], step)
        shutil.move(res["stl"], stl)
    except OSError as e:
        _cleanup(res)
        return {"ok": False, "reason": "模型搬运失败：%s: %s" % (type(e).__name__, e),
                "report": report, "engine": "cadquery-brep"}

    # DXF 证据对账（warn/ok，不阻断）
    try:
        report.setdefault("checks", []).extend(_dxf_checks(C, dxf))
    except Exception as e:                                   # noqa: BLE001
        report.setdefault("checks", []).append(
            {"code": "dxf.check", "level": "warn", "msg": "DXF 对账异常：%s" % type(e).__name__})

    progress(62, "B-Rep 外观网格（PBR 材质）")
    ap = export_appearance(res.get("mesh") or [], boxes, spec, base, force=True,
                           log=log, preview=preview)
    meta = {
        "ok": True, "engine": "cadquery-brep", "mode": mode,
        "version": VERSION, "schema": SCHEMA,
        "step": step, "stl": stl,
        "glb": ap.get("glb") or "", "html": ap.get("html") or "",
        "appearance": {"ok": bool(ap.get("ok")), "reason": ap.get("reason") or "",
                       "mesh": ap.get("mesh") or {}},
        "report": report,
        "constraints_path": "",
        "dxf": {"ok": bool(dxf.get("ok")), "source": dxf.get("source") or "",
                "units": dxf.get("units") or "", "entities": dxf.get("entities") or {},
                "reason": dxf.get("reason") or ""},
        "secs": round(time.time() - t0, 2),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "layout_sig": (layout_sig if ap.get("ok") else ""),
    }
    try:
        cp = base + ".brep.constraints.json"
        with io.open(cp, "w", encoding="utf-8") as f:
            json.dump(C, f, ensure_ascii=False)
        meta["constraints_path"] = cp
        with io.open(_brep_meta_path(base), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
    except OSError as e:
        log("⚠ B-Rep 报告落盘失败：%s" % e)
    _cleanup(res)
    cnt = report.get("counts") or {}
    log("🧩 B-Rep 通过：%d 件 / %d 产品 · 尺寸/闭合/装配三道闸门全过 · %.1fs"
        % (cnt.get("solids") or 0, len(report.get("products") or []), meta["secs"]))
    return meta
