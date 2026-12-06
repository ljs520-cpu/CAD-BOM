# -*- coding: utf-8 -*-
"""FreeCAD 几何副驾驶 · 本地确定性几何内核封装。

为什么需要它
============
Qwen3-VL-27B-FP8 这类 VLM 擅长「看图文案 / 识别构件 / 转录名称材质」，但**不具备几何推理
能力**：它算不出真实板件边长、分不清包围盒与真实轮廓、识别不了孔位。把它逼着去"猜毫米"
是 task 1 里「明细表规格字段空白、板件尺寸只能靠 DIMENSION 文本」的根因之一。

本模块把几何推理 100% 交给 FreeCAD 的 OCCT 内核（本地、免费、零 token、确定性），VLM 只负责
"识别 / 转录 / 归类"，需要数值时委托这里。这正是项目「确定性主干 + AI 副驾驶」方法论的延伸。

设计要点
========
· 通过 **FreeCADCmd.exe 子进程** 调用，而非把 FreeCAD 塞进项目 venv——两套 Python 环境彻底解耦，
  最稳，也天然适配后续「Qwen-MM-Plugins freecad 的 MCP 外壳」（MCP server 同样 spawn FreeCADCmd）。
· FreeCAD 缺失时 `measure()` 返回 `{"ok": False, "reason": "freecad_not_found"}`，
  管线**优雅降级**（确定性增强是可选加速器，不是硬依赖）。
· 输入建议传 DXF（DWG 经 libredwg dwg2dxf 已转好）；含非 ASCII 路径时自动复制到临时 ASCII 路径，
  避免 FreeCADCmd 的命令行编码问题。

对接 Qwen-MM-Plugins / MCP
==========================
本模块是「几何能力」的单一事实来源。将来要做 Qwen-MM-Plugins freecad 的 MCP server，
直接把它包成 MCP tool（每个函数 = 一个 tool）即可，无需两套实现。
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 common/freecad_geom.py ---
import os as _zone_os2, sys as _zone_sys2
_zone_root2 = _zone_os2.path.dirname(_zone_os2.path.dirname(_zone_os2.path.abspath(__file__)))
if _zone_root2 not in _zone_sys2.path:
    _zone_sys2.path.insert(0, _zone_root2)

import os
import sys
import json
import time
import shutil
import hashlib
import tempfile
import threading
import subprocess
from collections import OrderedDict

# ----------------------------------------------------------------------------
# FreeCADCmd.exe 发现：优先 FREECAD_CMD 环境变量，再扫已知安装位（限制深度，不扫全盘）
# ----------------------------------------------------------------------------
# ★ 2026-10-22（服务器部署实测：③ 几何副驾驶卡 626s）：
#   find_freecad_cmd 无缓存时，每次解析 is_available()+measure() 各扫一遍盘；
#   服务器盘大（或有网络盘）单遍 os.walk 即分钟级 → 进度条停在「FreeCAD 确定性量测中」
#   好几百秒，根本没跑到量测（真量测只有 20s 超时闸门）。故：结果进程内缓存 +
#   FREECAD_CMD=off 显式关闭（没装 FreeCAD 的服务器零开销跳过）。
_FC_CMD_CACHE = {"done": False, "path": None}


def find_freecad_cmd():
    """返回 FreeCADCmd.exe 绝对路径；找不到返回 None。

    三种用法（推荐顺序）：
      1. FREECAD_CMD 指向 FreeCADCmd.exe 全路径 → 免扫描秒发现（服务器部署推荐）；
      2. FREECAD_CMD=off（或 0/false/disabled/none）→ 不扫盘直接返回 None，
         几何副驾驶整段跳过（本就是可选加速器，BOM 结果走矢量/AI 路径不受影响）；
      3. 都不设 → 扫已知安装位（限深 5 层），**结果进程内缓存，只扫一次**。
    """
    if _FC_CMD_CACHE["done"]:
        return _FC_CMD_CACHE["path"]
    env = (os.environ.get("FREECAD_CMD") or "").strip()
    if env.lower() in ("off", "0", "false", "disabled", "none"):
        _FC_CMD_CACHE.update(done=True, path=None)
        return None
    found = None
    if env and os.path.isfile(env):
        found = env
    else:
        bases = []
        la = os.environ.get("LOCALAPPDATA")
        if la:
            bases.append(os.path.join(la, "Programs"))
        for p in (r"C:\Program Files", r"C:\Program Files (x86)", "D:\\", "E:\\"):
            if os.path.isdir(p):
                bases.append(p)
        for base in bases:
            for root, dirs, files in os.walk(base):
                # 限制扫描深度（相对 base 不超过 5 层），避免扫全盘卡死
                if root[len(base):].count(os.sep) > 5:
                    dirs[:] = []
                    continue
                for f in files:
                    if f.lower() == "freecadcmd.exe":
                        found = os.path.join(root, f)
                        break
                if found:
                    break
            if found:
                break
    _FC_CMD_CACHE.update(done=True, path=found)
    return found


def is_available():
    return find_freecad_cmd() is not None


# ----------------------------------------------------------------------------
# 内嵌 FreeCAD 量测脚本：在 FreeCAD 自己的 Python 里跑，把结果打成 JSON 打到 stdout
# 用 ===FCJSON=== / ===END=== 标记包裹，父进程只抽取中间这段，忽略 FreeCAD 启动噪声
# ----------------------------------------------------------------------------
_MEASURE_SCRIPT = r'''
import sys, json, os, re, math
# 源文件路径优先走环境变量（FreeCADCmd 把第二个位置参数当成「要打开的文档」而非脚本参数，
# 会导致脚本不执行；故用 env 传入，脚本作为唯一位置参数传给 FreeCADCmd）。
src = os.environ.get("FC_SRC_PATH") or (sys.argv[1] if len(sys.argv) > 1 else "")
out = {"ok": False}

# 确保能 import common.drawing_units（FreeCAD 子进程独立 Python，默认不含项目根）
_fc_root = os.environ.get("FC_PROJECT_ROOT")
if _fc_root and _fc_root not in sys.path:
    sys.path.insert(0, _fc_root)

# ---------------------------------------------------------------------------
# 图纸单位校正（关键 Bug 修复 · 2026-10-10）
# ---------------------------------------------------------------------------
# 现象：一张「按 mm 画」的图，只要头部声明了 INSUNITS=6(米)，FreeCAD 的 DXF 导入就会
# 按「声明单位 → mm」换算，把所有尺寸放大 1000 倍（实测 800 → 800000mm，3000 → 3000000mm）。
# 此时若把结果当「权威几何」喂给 VLM，模型会照着错的数填，比不给几何更糟。
#
# 为什么不用 FreeCAD 的 dxfScaling 偏好：insert() 走的是 C++ 导入器 _import_dxf_file()，
# 它不调用 readPreferences()，设 dxfScaling 完全不生效（已验证源码路径）。
#
# 方案（2026-11-09 统一）：FreeCAD 已按声明因子 f_decl 把原始坐标换算成 mm。先用 f_decl
# 还原原始坐标量级，交给 common.drawing_units 裁决真实因子 f_true，再把 FreeCAD 结果整体
# × (f_true / f_decl)。不再默认「原生坐标恒为 mm」，真米/厘米/英寸画也能正确换算。

def _read_insunits(path):
    """从 DXF 文本头部取 $INSUNITS（只读前 256KB，够用且不会因大文件变慢）。"""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            head = f.read(262144)
    except Exception:
        return 0
    m = re.search(r"\$INSUNITS\s*\n\s*70\s*\n\s*(\d+)", head)
    if not m:
        return 0
    try:
        return int(m.group(1))
    except Exception:
        return 0
try:
    import FreeCAD
    import importDXF
    doc = FreeCAD.newDocument("geom")
    _, ext = os.path.splitext(src)
    ext = (ext or "").lower()
    if ext == ".dxf":
        importDXF.insert(src, doc.Name)
    elif ext == ".dwg":
        try:
            import importDWG
            importDWG.insert(src, doc.Name)
        except Exception as e:
            out = {"ok": False, "reason": "dwg_requires_oda_or_convert: %s" % str(e)[:200]}
            raise
    else:
        FreeCAD.open(src)
    FreeCAD.Console.PrintLog("objects=%d\n" % len(doc.Objects))
    objects = []
    # 整体包围盒在**同一遍**里累积：旧版先遍历一遍对象量测，再遍历一遍收集 Shape、
    # 最后 Part.makeCompound 重建拓扑求 bbox —— 后两遍纯属重复（同一批 Shape 的
    # bbox 已算过）。联合包围盒 == Compound 包围盒（已实测逐位相同），故直接 min/max。
    _ov = None
    for obj in doc.Objects:
        sh = getattr(obj, "Shape", None)
        if sh is None:
            continue
        bb = sh.BoundBox
        # 空 Compound（如没有实际图元的 Model_Space / Paper_Space 块定义）包围盒是
        # ±inf：会让下面 round() 抛错、并把 -inf 灌进 AI 载荷。直接剔除，不计入对象数。
        try:
            if not all(math.isfinite(getattr(bb, k)) for k in
                       ("XMin", "YMin", "ZMin", "XMax", "YMax", "ZMax",
                        "XLength", "YLength", "ZLength")):
                continue
        except Exception:
            continue
        rec = {
            "name": obj.Name,
            "label": obj.Label,
            "shape_type": sh.ShapeType,
            "bbox": {
                "xmin": round(bb.XMin, 3), "ymin": round(bb.YMin, 3), "zmin": round(bb.ZMin, 3),
                "xmax": round(bb.XMax, 3), "ymax": round(bb.YMax, 3), "zmax": round(bb.ZMax, 3),
                "xlen": round(bb.XLength, 3), "ylen": round(bb.YLength, 3), "zlen": round(bb.ZLength, 3),
            },
        }
        try:
            rec["area"] = round(sh.Area, 3)
        except Exception:
            pass
        try:
            rec["volume"] = round(sh.Volume, 3)
        except Exception:
            pass
        # Edges/Faces 是昂贵属性（每次访问都重建拓扑元组）—— 一次取出复用，
        # 旧版 sh.Edges 取了两次、每个面的 f.Wires 也取了两次。
        _edges = _faces = None
        try:
            _edges = sh.Edges
            _faces = sh.Faces
            rec["edges"] = len(_edges)
            rec["faces"] = len(_faces)
            rec["edge_length"] = round(sum(e.Length for e in _edges), 3)
        except Exception:
            pass
        # 孔位：面里除外轮廓外的内环(wire)数 = 该面孔数
        holes = 0
        try:
            for f in (_faces or ()):
                try:
                    _nw = len(f.Wires)
                    if _nw > 1:
                        holes += (_nw - 1)
                except Exception:
                    pass
        except Exception:
            pass
        rec["holes"] = holes
        objects.append(rec)
        if _ov is None:
            _ov = [bb.XMin, bb.YMin, bb.ZMin, bb.XMax, bb.YMax, bb.ZMax]
        else:
            _ov[0] = min(_ov[0], bb.XMin); _ov[1] = min(_ov[1], bb.YMin)
            _ov[2] = min(_ov[2], bb.ZMin)
            _ov[3] = max(_ov[3], bb.XMax); _ov[4] = max(_ov[4], bb.YMax)
            _ov[5] = max(_ov[5], bb.ZMax)
    # 整体包围盒（取所有有限对象的联合；与旧版 Compound bbox 等价）
    overall = None
    if _ov is not None:
        overall = {"xlen": round(_ov[3] - _ov[0], 3),
                   "ylen": round(_ov[4] - _ov[1], 3),
                   "zlen": round(_ov[5] - _ov[2], 3)}

    # ===== 单位校正（统一走 common.drawing_units）=====
    # DXF 能按文本读 $INSUNITS；DWG 二进制读不到按 0 处理，靠坐标量级推断。
    if ext == ".dxf":
        _ins = _read_insunits(src)
    else:
        _ins = 0
    from common import drawing_units as _du
    f_decl = _du.insunits_to_mm(_ins)[0]
    _fc_max = max([overall.get("xlen") or 0, overall.get("ylen") or 0] + [0]) if overall else 0
    _raw_max = (_fc_max / f_decl) if f_decl else None
    _unit = _du.resolve_drawing_unit(insunits=_ins, max_dim=_raw_max)
    f_true = float(_unit["mm_per_unit"])
    g = (f_true / f_decl) if f_decl else 1.0
    g2, g3 = g * g, g * g * g
    if g != 1.0:
        # 线长类 ÷f ｜ 面积 ÷f² ｜ 体积 ÷f³ —— 幂次不能错，否则算价面积/体积全废
        for rec in objects:
            bb = rec.get("bbox") or {}
            for k in ("xmin", "ymin", "zmin", "xmax", "ymax", "zmax",
                      "xlen", "ylen", "zlen"):
                if bb.get(k) is not None:
                    bb[k] = round(bb[k] * g, 3)
            if rec.get("area") is not None:
                rec["area"] = round(rec["area"] * g2, 3)
            if rec.get("volume") is not None:
                rec["volume"] = round(rec["volume"] * g3, 3)
            if rec.get("edge_length") is not None:
                rec["edge_length"] = round(rec["edge_length"] * g, 3)
        if overall:
            for k in ("xlen", "ylen", "zlen"):
                if overall.get(k) is not None:
                    overall[k] = round(overall[k] * g, 3)

    out = {"ok": True, "source": src, "object_count": len(objects),
           "objects": objects, "overall_bbox": overall,
           "units": _unit}
except Exception as e:
    if not isinstance(out, dict) or not out.get("ok"):
        out = {"ok": False, "reason": "freecad_error: %s" % str(e)[:300]}
print("===FCJSON===")
print(json.dumps(out, ensure_ascii=False))
print("===END===")
'''


def _run_freecad(fc_cmd, script_path, src_path, timeout=300):
    """调用 FreeCADCmd 跑量测脚本，抽取 JSON 段。"""
    # 源文件路径走环境变量，脚本作为唯一位置参数（避免 FreeCADCmd 把第二个参数当文档打开）
    env = dict(os.environ)
    env["FC_SRC_PATH"] = src_path
    # 让 FreeCAD 子进程能 import common.drawing_units（其独立 Python 默认不含项目根）
    _project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["FC_PROJECT_ROOT"] = _project_root
    _existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (_project_root + (os.pathsep + _existing_pp)
                         if _existing_pp else _project_root)
    try:
        # 以字节读取：FreeCAD 启动日志里可能混有非 UTF-8 字节（如 ± 等符号），
        # 若用 text=True 会因解码失败丢 stdout；改为 bytes + errors="replace" 保住 JSON 标记段。
        proc = subprocess.run(
            [fc_cmd, script_path],
            capture_output=True, timeout=timeout,
            env=env,
            # FreeCAD 会写一些配置/日志到用户目录，cwd 不影响
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "freecad_timeout"}
    except Exception as e:
        return {"ok": False, "reason": "subprocess_error: %s" % str(e)[:200]}
    out = (proc.stdout or b"").decode("utf-8", "replace")
    start = out.find("===FCJSON===")
    end = out.find("===END===")
    if start == -1 or end == -1:
        # 可能把错误打到了 stderr
        err = (proc.stderr or b"").decode("utf-8", "replace")[:400]
        return {"ok": False, "reason": "no_json_marker", "stderr": err}
    chunk = out[start + len("===FCJSON==="):end].strip()
    try:
        return json.loads(chunk)
    except Exception as e:
        return {"ok": False, "reason": "json_parse_error: %s" % str(e)[:200], "raw": chunk[:400]}


# ----------------------------------------------------------------------------
# 量测结果缓存：同一张图在一次服务生命周期里会被解析多次（重试 / 预览 / 勾选分区
# 再解析 / 前端重复点击），每次重新 spawn FreeCADCmd 的代价是**整段**量测
# （实测 1.6MB DXF ≈ 50s，20s 预算下必然超时）。按「路径+大小+mtime+超时」缓存，
# 成功结果长期有效；超时/失败结果只缓存 TTL（图纸没变就不要再白等 20s）。
#
# 单飞（single-flight）：同一键并发（双开页面/批量解析）只允许一个进程真正跑
# FreeCAD，其余等待并复用结果，避免 N 份子进程把机器打满。
# ----------------------------------------------------------------------------
_MEASURE_CACHE = OrderedDict()
_MEASURE_CACHE_MAX = 4
_MEASURE_CACHE_MAX_OBJ = 20000      # 超大结果不驻留内存（几十 MB/份），单飞仍保证只跑一次
_NEG_TTL = 600.0
_MEASURE_LOCK = threading.Lock()
_MEASURE_INFLIGHT = {}
_SCRIPT_PATH = None

# ---------------------------------------------------------------------------
# 成本模型（证据式预判）：20s 预算下，1.6MB DXF 实测要 50~67s —— 一定跑不完，
# 但旧逻辑每次仍 spawn 一个 FreeCADCmd 白等满 20s。这里只做**有证据的跳过**：
#   · 同量级（≤1.05×）的图曾跑满预算超时 → 更大的图直接跳过；
#   · 就近量级（0.5~2×）的成功耗时按大小线性外推 > 预算的 1.1 倍 → 跳过。
# 不做跨量级外推（小图除 import 固定开销后单 MB 更贵，外推会误杀中等图）。
# 样本落盘到 %TEMP%：服务重启后仍记得「这批量级的图本机跑不完」。
# FREECAD_GEOM_COST=off 可关闭。
# ---------------------------------------------------------------------------
_COST_PATH = os.path.join(tempfile.gettempdir(), "fc_geom_cost.json")
_COST_SAMPLES = []                 # [(size_mb, secs, completed, budget)]
_COST_MAX = 32
_COST_LOADED = False


def _cost_disabled():
    return (os.environ.get("FREECAD_GEOM_COST") or "").strip().lower() in (
        "off", "0", "false", "disabled", "none")


def _cost_load():
    global _COST_LOADED
    if _COST_LOADED:
        return
    _COST_LOADED = True
    if _cost_disabled():
        return
    try:
        with open(_COST_PATH, "r", encoding="utf-8") as f:
            rows = json.load(f)
        for r in rows if isinstance(rows, list) else []:
            mb, secs, ok, budget = (float(r[0]), float(r[1]), bool(r[2]), float(r[3]))
            if mb > 0 and secs > 0 and budget > 0:
                _COST_SAMPLES.append((mb, secs, ok, budget))
    except Exception:                                        # noqa: BLE001
        pass


def _cost_save():
    if _cost_disabled():
        return
    try:
        tmp = "%s.%d.tmp" % (_COST_PATH, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump([list(s) for s in _COST_SAMPLES[-_COST_MAX:]], f)
        os.replace(tmp, _COST_PATH)
    except Exception:                                        # noqa: BLE001
        pass


def _cost_note(size_mb, secs, completed, budget):
    """记一条实测样本。只记「完成」和「跑满预算超时」两种（其余是环境问题，无成本意义）。"""
    if _cost_disabled():
        return
    try:
        if not size_mb or size_mb <= 0 or not secs or secs <= 0:
            return
        with _MEASURE_LOCK:
            _cost_load()
            _COST_SAMPLES.append((float(size_mb), float(secs), bool(completed),
                                  float(budget)))
            del _COST_SAMPLES[:-_COST_MAX]
            _cost_save()
    except Exception:                                        # noqa: BLE001
        pass


def _cost_prediction(size_mb, timeout):
    """返回跳过理由 dict 或 None。只接受**能证明跑不完**的证据。"""
    if _cost_disabled() or not size_mb or size_mb <= 0:
        return None
    with _MEASURE_LOCK:
        _cost_load()
        samples = list(_COST_SAMPLES)
    for mb, secs, completed, budget in samples:
        if not completed:
            # 超时样本：它跑满的预算本身是耗时下界；只有下界就超过本次预算才算证据
            if mb <= size_mb * 1.05 and budget >= timeout * 0.95:
                return {"size_mb": round(size_mb, 2), "evidence_mb": round(mb, 2),
                        "evidence": "同量级图曾跑满 %.0fs 预算仍未完成" % budget}
        elif 0.5 * mb <= size_mb <= 2.0 * mb and mb > 0:
            predicted = secs * (size_mb / mb)
            if predicted > timeout * 1.1:
                return {"size_mb": round(size_mb, 2), "evidence_mb": round(mb, 2),
                        "predicted_secs": round(predicted, 1),
                        "evidence": "就近量级 %.2fMB 实测 %.1fs，按规模外推 %.1fs"
                                    % (mb, secs, predicted)}
    return None


def _measure_key(path, timeout):
    try:
        st = os.stat(path)
        return (os.path.abspath(path), int(st.st_size),
                int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
                float(timeout))
    except Exception:
        return None


def _cache_lookup(key):
    ent = _MEASURE_CACHE.get(key)
    if not ent:
        return None
    res, ts, negative = ent
    if negative and (time.time() - ts) > _NEG_TTL:
        _MEASURE_CACHE.pop(key, None)
        return None
    _MEASURE_CACHE.move_to_end(key)
    out = dict(res)
    out["cache_hit"] = True
    return out


def _cache_store(key, res):
    if res.get("reason") == "freecad_not_found":
        return                    # 环境事实（没装 FreeCAD）不进缓存，装上后立刻生效
    negative = not res.get("ok")
    if not negative and int(res.get("object_count") or 0) > _MEASURE_CACHE_MAX_OBJ:
        return                    # 太大不缓存；并发方仍能从 single-flight 槽位拿到结果
    _MEASURE_CACHE[key] = (res, time.time(), negative)
    _MEASURE_CACHE.move_to_end(key)
    while len(_MEASURE_CACHE) > _MEASURE_CACHE_MAX:
        _MEASURE_CACHE.popitem(last=False)


def _measure_script_path():
    """量测脚本写到固定临时文件，只写一次（旧版每次 mkstemp + 写完再删）。

    文件名取脚本内容哈希：内容一改（改量测逻辑）自动换文件，不会读到旧脚本；
    并发线程/进程写同一个目标 → 各自写唯一临时名再原子 replace。
    """
    global _SCRIPT_PATH
    if _SCRIPT_PATH and os.path.isfile(_SCRIPT_PATH):
        return _SCRIPT_PATH
    name = "fc_geom_%s.py" % hashlib.sha1(
        _MEASURE_SCRIPT.encode("utf-8")).hexdigest()[:12]
    p = os.path.join(tempfile.gettempdir(), name)
    with _MEASURE_LOCK:
        if os.path.isfile(p):
            _SCRIPT_PATH = p
            return p
        tmp = "%s.%d.%d.tmp" % (p, os.getpid(), threading.get_ident())
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(_MEASURE_SCRIPT)
            os.replace(tmp, p)                # 原子落盘：不会读到半截脚本
        except Exception:                                        # noqa: BLE001
            try:
                os.remove(tmp)
            except (Exception, SystemExit):
                pass
        _SCRIPT_PATH = p
        return p


def _measure_uncached(path, timeout):
    """真正跑一次 FreeCADCmd（无缓存/无单飞；measure 内部使用）。"""
    fc = find_freecad_cmd()
    if not fc:
        return {"ok": False, "reason": "freecad_not_found"}
    # ★ 2026-11-03：DWG 先走 cad_dxf 的 LibreDWG→DXF 缓存（与 ezdxf 路径共享同一份转换产物）。
    #   cad_dxf._libredwg_to_dxf 自带磁盘级缓存（源路径+大小+mtime 键，输出 {源}_lrdwg.dxf），
    #   第一次转换 ~10s，之后 hit → 零成本。FreeCAD 原生 importDWG 每次 spawn 都自己转一遍，
    #   同一张图在 ezdxf 路径和 FreeCAD 路径各转一次 = 白烧 ~10s。
    #   LibreDWG 缺失时 graceful fallback → FreeCAD 自转（行为不变）。
    work = path
    try:
        _ext = (os.path.splitext(path)[1] or "").lower()
        if _ext == ".dwg":
            try:
                from backend.cad_dxf import _libredwg_to_dxf      # 函数内 import 避免循环
                _dxf = _libredwg_to_dxf(path)
                if _dxf and os.path.isfile(_dxf):
                    work = _dxf                                  # 命中共享缓存
            except Exception:                                  # noqa: BLE001
                pass                                            # LibreDWG 缺失 → fallback
    except Exception:                                          # noqa: BLE001
        pass
    # 非 ASCII 路径（中文/全角符号）复制成临时 ASCII 名，规避 FreeCADCmd 编码坑
    tmp_src = None
    if not work.isascii():
        ext = os.path.splitext(work)[1] or ".dxf"
        fd, tmp_src = tempfile.mkstemp(suffix=ext, prefix="fc_measure_")
        os.close(fd)
        try:
            shutil.copyfile(work, tmp_src)
            work = tmp_src
        except Exception:
            pass                    # 复制失败则退回原路径；空临时文件由 finally 清理
    try:
        res = _run_freecad(fc, _measure_script_path(), work, timeout=timeout)
    finally:
        if tmp_src and os.path.isfile(tmp_src):
            try:
                os.remove(tmp_src)
            except (Exception, SystemExit):
                pass
    # 喂给 FreeCAD 的是临时 ASCII 副本 / 共享 DXF 副本；对调用方如实回报真实源路径
    if isinstance(res, dict) and work != path and res.get("source") == work:
        res["source"] = path
    return res


def measure(path, timeout=300, use_cache=True):
    """对 DXF/DWG 做确定性几何量测，返回结构化 dict。

    2026-11-09 单位校正（统一走 common.drawing_units）：FreeCAD 按声明因子 f_decl 把原始
    坐标换算成 mm；本函数还原原始量级后由 drawing_units 裁决真实因子 f_true，再把结果
    × (f_true/f_decl)。mm 原生图不改动，真米/厘米/英寸图正确换算，声明与画法冲突时以
    量级为准并标记可疑。所有返回值单位统一为 mm，可直接进算价/AI 载荷。

    返回示例（成功）：
      {"ok": True, "object_count": N, "objects": [{name,label,shape_type,bbox,area,
       edge_length,edges,faces,holes}, ...], "overall_bbox": {xlen,ylen,zlen},
       "units": {mm_per_unit, policy, suspicious, ...}}
    units.suspicious=True 表示量级歧义或换算后外廓出界（家具件不可能）→
    调用方应提示人工确认，不要静默当权威几何用。
    失败：
      {"ok": False, "reason": "freecad_not_found" | "freecad_timeout" | "no_json_marker" | ...}

    2026-10-22 重复动作治理：use_cache=True（默认）时按源文件身份缓存结果并做单飞；
    缓存命中返回浅拷贝（多一个 cache_hit=True，对象列表共享只读）。需要强制实测
    （如刚覆盖了同路径同 mtime 的文件）时传 use_cache=False。
    """
    key = _measure_key(path, timeout) if use_cache else None
    if key is None:
        return _measure_uncached(path, timeout)
    path = str(path)
    with _MEASURE_LOCK:
        hit = _cache_lookup(key)
        if hit is not None:
            return hit
    # 成本模型预判：有证据表明本机在 timeout 内跑不完 → 直接跳过，不 spawn、不白等
    try:
        _mb = os.path.getsize(path) / 1048576.0
    except Exception:                                        # noqa: BLE001
        _mb = 0.0
    _pred = _cost_prediction(_mb, float(timeout))
    if _pred is not None:
        # 不写结果缓存：预判本身是微秒级，而写缓存会与「另一线程刚跑完的真实结果」抢键
        return {"ok": False, "reason": "freecad_skip_predicted_slow",
                "size_mb": _pred["size_mb"], "evidence": _pred["evidence"],
                **({"predicted_secs": _pred["predicted_secs"]}
                   if _pred.get("predicted_secs") else {})}
    with _MEASURE_LOCK:
        hit = _cache_lookup(key)           # 预判期间别的线程可能已跑完
        if hit is not None:
            return hit
        slot = _MEASURE_INFLIGHT.get(key)
        if slot is None:
            slot = {"ev": threading.Event(), "res": None}
            _MEASURE_INFLIGHT[key] = slot
            owner = True
        else:
            owner = False
    if not owner:
        # 同键已有实测在跑：等它，而不是再 spawn 一份 FreeCADCmd
        slot["ev"].wait(timeout=float(timeout) + 30.0)
        if slot.get("res") is not None:
            out = dict(slot["res"])
            out["cache_hit"] = True
            return out
        with _MEASURE_LOCK:
            hit = _cache_lookup(key)
        if hit is not None:
            return hit
        # 极端情况（owner 异常退出没写结果）→ 自己补跑一次，保证有结果
        return _measure_uncached(path, timeout)
    _t0 = time.time()
    try:
        res = _measure_uncached(path, timeout)
        _secs = time.time() - _t0
        # 只把「完成」和「跑满预算超时」记进成本模型；其余失败与耗时无关
        if res.get("ok") or res.get("reason") == "freecad_timeout":
            if res.get("reason") == "freecad_timeout":
                _secs = max(_secs, float(timeout))     # 超时即跑满预算（下界）
            _cost_note(_mb, _secs, bool(res.get("ok")), float(timeout))
        slot["res"] = res                 # 先给等待者，再写缓存（大结果可能不入缓存）
        with _MEASURE_LOCK:
            _cache_store(key, res)
        return res
    finally:
        with _MEASURE_LOCK:
            _MEASURE_INFLIGHT.pop(key, None)
        slot["ev"].set()



# ----------------------------------------------------------------------------
# 给 AI 的载荷挑选：真实大图会把每张实体炸成几万个 Vertex/Edge 碎片
# ----------------------------------------------------------------------------
def select_for_prompt(geom, limit=40, min_extent_mm=1.0):
    """从量测结果里挑「值得喂给模型」的对象，避免把几万行碎片灌进提示词。

    为什么必须挑：真实 CWG 实测 object_count=73488，其中绝大多数是 Vertex(点) 和
    零面积 Edge 碎片——全塞进载荷只会淹没模型、撑爆上下文，真正有用的板件反而看不见。

    规则（确定性、无需模型）：
      · 剔除 Vertex（点没有尺寸含义）
      · 剔除长宽都小于 min_extent_mm 的退化对象（点状/极短碎边）
      · 按「面积」降序取前 limit 个（面积缺失时用 bbox 面积兜底）——板件越大越可能是主体
    返回值同时带 object_count_total，让模型知道整体规模（"还有 N 个未列出"）。
    """
    objs = (geom or {}).get("objects") or []
    cand = []
    for o in objs or []:
        if o.get("shape_type") == "Vertex":
            continue
        b = o.get("bbox") or {}
        x = b.get("xlen") or 0.0
        y = b.get("ylen") or 0.0
        if max(x, y) < min_extent_mm:
            continue
        area = o.get("area") or 0.0
        if not area:
            area = x * y
        cand.append((area, o))
    cand.sort(key=lambda t: -t[0])
    keys = ("label", "shape_type", "bbox", "area", "edge_length", "holes")
    return {
        "object_count_total": len(objs),
        "shown": min(limit, len(cand)),
        "objects": [{k: o.get(k) for k in keys} for _, o in cand[:limit]],
    }


# ----------------------------------------------------------------------------
# 确定性增强：把 FreeCAD 量测结果按包围盒匹配回 ezdxf 的轮廓，回填权威尺寸
# （不依赖模型；cad 模式 ②b 之后调用，让 VLM 拿到的是可信数值而非 bbox 猜测）
# ----------------------------------------------------------------------------
def match_by_bbox(contours, fc_objects, tol_mm=2.0):
    """把 ezdxf 轮廓(含 size_mm/bbox) 与 FreeCAD 对象(含 bbox) 按包围盒尺寸匹配。

    返回 list[(contour_index, fc_object)]，未匹配到的轮廓不在其中。
    匹配键：xlen/ylen 取较大者为「长」、较小者为「宽」，双向容差 tol_mm。
    """
    if not fc_objects:
        return []
    matched = []
    used = set()
    for ci, c in enumerate(contours or []):
        cb = c.get("bbox") or []
        if len(cb) != 4:
            continue
        cw = abs(cb[2] - cb[0]); ch = abs(cb[3] - cb[1])
        c_long, c_short = max(cw, ch), min(cw, ch)
        best, best_diff = None, 1e9
        for fi, fo in enumerate(fc_objects):
            if fi in used:
                continue
            bb = fo.get("bbox") or {}
            fw = bb.get("xlen") or 0.0; fh = bb.get("ylen") or 0.0
            if not fw or not fh:
                continue
            f_long, f_short = max(fw, fh), min(fw, fh)
            diff = abs(f_long - c_long) + abs(f_short - c_short)
            if diff < best_diff:
                best_diff, best = diff, fi
        if best is not None and best_diff <= 2 * tol_mm:
            matched.append((ci, fc_objects[best]))
            used.add(best)
    return matched


if __name__ == "__main__":
    # 自检：传入一个 DXF/DWG 路径打印量测结果
    if len(sys.argv) < 2:
        print("用法: python freecad_geom.py <file.dxf|dwg>")
        print("FreeCADCmd 可用:", is_available())
        sys.exit(0)
    res = measure(sys.argv[1])
    print(json.dumps(res, ensure_ascii=False, indent=2))
