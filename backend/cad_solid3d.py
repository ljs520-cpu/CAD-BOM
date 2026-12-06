# -*- coding: utf-8 -*-
"""三维 DWG 读取：用开源 OpenCADStudio 读取 3DSOLID 并出 BOM 几何行。

为什么单独一个模块
------------------
2026-11-26 用户实测某三视图 DWG：LibreDWG 导出的 DXF 只有 936 个
实体、3DSOLID 的 ACIS 数据为空，预览只剩图框，BOM 0 行。问题不在图纸损坏，
而在当前链路（LibreDWG→DXF→ezdxf）没有 ACIS 三维内核。

OpenCADStudio（https://github.com/HakanSeven12/OpenCADStudio，Rust/GPLv3）
原生读 DWG/DXF，能打开 3DSOLID 并通过 MCP 暴露：
  · `ocs_query`      按类型查实体（3D Solid 297 个，句柄稳定）；
  · `ocs_measure`    精确返回每个实体的 bbox / 体积 / 面积 / 三角面数；
  · `ocs_capture`    直接渲染整张图纸（图纸空间 + 模型空间），解决预览空白。
本模块把这三件事收敛成后端能力，前端只渲染结果（用户偏好：前端不做业务计算）。

输出约定
--------
`extract()` 返回：
    {
      "reader": "OpenCADStudio 2026.47",
      "solid_count": 297, "valid_count": 252,
      "clusters": [...], "selected_cluster": {...},
      "rows": [BOM 行 ...],          # 可直接并入 attributes
      "preview_png": "...png",       # 整图预览（可空）
      "measure_json": "...json",     # 原始量测缓存
    }

BOM 行按「同角色 + 同包围盒尺寸」聚合数量；名称先用几何角色（床头竖条/床板/
侧边梁/脚柱…），材质留空交给现有物料规则补，不臆造牌号。
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

_OCS_ENV = "OPEN_CAD_STUDIO"
_OCS_VERSION_CACHE: Dict[str, str] = {}
_MEASURE_CACHE: Dict[str, dict] = {}
_SOLID_FLAG_CACHE: Dict[str, Tuple[float, int]] = {}
_LOCK = threading.RLock()
_CACHE_VER = "s3d-20261126-3"   # 代码口径变更（聚类选择/角色名）时缓存自动失效


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_open_cad_studio() -> str:
    """定位 OpenCADStudio 可执行文件；没有返回空串（主链自动退回旧链路）。"""
    env = str(os.environ.get(_OCS_ENV) or "").strip()
    cands = []
    if env:
        cands.append(env)
    root = _project_root()
    cands.extend([
        os.path.join(root, "_tools", "OpenCADStudio", "extracted",
                     "Open CAD Studio", "OpenCADStudio.exe"),
        os.path.join(root, "tools", "OpenCADStudio", "OpenCADStudio.exe"),
        r"C:\Program Files\OpenCADStudio\OpenCADStudio.exe",
    ])
    for p in cands:
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    # PATH 兜底（用户自行安装/加入 PATH 的情况）
    for name in ("OpenCADStudio.exe", "OpenCADStudio"):
        p = shutil.which(name)
        if p:
            return os.path.abspath(p)
    return ""


def available() -> bool:
    return bool(find_open_cad_studio())


def _cache_dir() -> str:
    d = os.path.join(tempfile.gettempdir(), "cad_solid3d")
    os.makedirs(d, exist_ok=True)
    return d


def _file_sig(path: str) -> str:
    try:
        st = os.stat(path)
        return "%s|%d|%d|%s" % (os.path.abspath(path), int(st.st_size),
                                int(st.st_mtime_ns), _CACHE_VER)
    except Exception:                                        # noqa: BLE001
        return os.path.abspath(path) + "|" + _CACHE_VER


def _cache_file(path: str, suffix: str) -> str:
    h = hashlib.sha1(_file_sig(path).encode("utf-8", "ignore")).hexdigest()[:20]
    return os.path.join(_cache_dir(), h + suffix)


def _sheet_cache(path: str) -> str:
    return _cache_file(path, "_sheet.png")


class _MCPClient:
    """最小 MCP stdio 客户端：只做 initialize / tools/call，不依赖 mcp SDK。"""

    def __init__(self, exe: str, timeout: float = 90.0):
        self.exe = exe
        self.timeout = timeout
        self.proc = None
        self.q: "queue.Queue[str]" = queue.Queue()
        self._next_id = 1

    def start(self):
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [self.exe, "--mcp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            creationflags=flags,
        )
        threading.Thread(target=self._reader, daemon=True).start()
        self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "cad-bom-backend", "version": "0"},
        }, timeout=max(30.0, self.timeout))
        # MCP 通知没有响应，不能走 _rpc
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        return self

    def _reader(self):
        try:
            for line in self.proc.stdout:
                if line:
                    self.q.put(line)
        except Exception:                                    # noqa: BLE001
            pass

    def _write(self, obj: dict):
        if not self.proc or self.proc.stdin is None:
            raise RuntimeError("OpenCADStudio 进程未启动")
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _rpc(self, method: str, params: dict, timeout: Optional[float] = None) -> dict:
        rid = self._next_id
        self._next_id += 1
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.time() + float(timeout or self.timeout)
        while time.time() < deadline:
            try:
                line = self.q.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            try:
                msg = json.loads(line)
            except Exception:                                # noqa: BLE001
                continue
            if msg.get("id") == rid:
                if msg.get("error"):
                    raise RuntimeError("OpenCADStudio %s 失败: %s"
                                       % (method, str(msg.get("error"))[:200]))
                return msg
        raise TimeoutError("OpenCADStudio %s 超时（%ss）" % (method, timeout or self.timeout))

    def call(self, name: str, arguments: dict, timeout: Optional[float] = None) -> dict:
        msg = self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout)
        result = msg.get("result") or {}
        if result.get("isError"):
            raise RuntimeError("OpenCADStudio %s 返回错误: %s"
                               % (name, str(result.get("content"))[:200]))
        return result

    def close(self):
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(5)
                except Exception:                            # noqa: BLE001
                    self.proc.kill()
        except Exception:                                    # noqa: BLE001
            pass


def _structured(result: dict) -> dict:
    return result.get("structuredContent") or {}


def _open_session(client: _MCPClient, path: str) -> str:
    r = _structured(client.call("ocs_open", {"path": path}, timeout=max(60.0, client.timeout)))
    sess = (r.get("state") or {}).get("session_id") or ""
    if not sess:
        raise RuntimeError("OpenCADStudio 打开图纸失败：%s" % str(r)[:200])
    return sess


def _query_solids(client: _MCPClient, sess: str) -> List[str]:
    r = _structured(client.call("ocs_query", {
        "ocs_session_id": sess, "type": "3D Solid",
        "detail": "summary", "limit": 10000,
    }, timeout=max(60.0, client.timeout)))
    return [str(e.get("handle") or "") for e in (r.get("entities") or [])
            if str(e.get("handle") or "").strip()]


def _query_texts(client: _MCPClient, sess: str) -> List[str]:
    """图纸空间/模型空间的 MText/Text 文字，用于取标题栏产品规格。"""
    out: List[str] = []
    for typ in ("MText", "Text"):
        try:
            r = _structured(client.call("ocs_query", {
                "ocs_session_id": sess, "type": typ,
                "detail": "full", "limit": 3000,
            }, timeout=max(60.0, client.timeout)))
        except Exception:                                    # noqa: BLE001
            continue
        for e in (r.get("entities") or []):
            pr = e.get("properties") or {}
            val = pr.get("value") or pr.get("text") or pr.get("contents") or ""
            if isinstance(val, list):
                val = " ".join(str(x) for x in val)
            val = str(val or "").strip()
            if val:
                out.append(val)
    return out


_SPEC_RE = re.compile(
    r"(\d{2,5})\s*(?:W|宽)\s*[*×xX]\s*(\d{1,4})\s*(?:D|深)\s*[*×xX]\s*(\d{1,4})\s*(?:H|高)",
    re.I)


def _parse_target_dims(texts: Iterable[str]) -> List[float]:
    for t in texts:
        m = _SPEC_RE.search(str(t or ""))
        if m:
            return [float(m.group(1)), float(m.group(2)), float(m.group(3))]
    return []


def _pick_cluster(groups: List[List[dict]], target: List[float]) -> List[dict]:
    """按标题栏总宽/深/高选装配体；没有规格时退回实体数最多的一簇。"""
    if not groups:
        return []
    if not target or len(target) != 3:
        return max(groups, key=len)
    ts = sorted(float(x) for x in target)

    def score(g: List[dict]) -> float:
        cs = sorted(_volume(_bbox_of(g)))
        return sum(abs(c - t) / max(t, 1.0) for c, t in zip(cs, ts))
    return min(groups, key=score)


def _measure(client: _MCPClient, sess: str, handles: List[str]) -> List[dict]:
    if not handles:
        return []
    r = _structured(client.call("ocs_measure", {
        "ocs_session_id": sess, "handles": handles,
    }, timeout=max(120.0, client.timeout)))
    return list(r.get("measurements") or [])


def _capture_sheet(client: _MCPClient, sess: str, out_png: str) -> bool:
    """渲染整张图纸并裁掉大片灰底。返回是否成功。"""
    try:
        from PIL import Image, ImageChops
    except Exception:                                    # noqa: BLE001
        Image = None
    r = client.call("ocs_capture", {
        "ocs_session_id": sess, "view": "extents",
        "delivery": "inline", "max_dimension": 2400,
    }, timeout=max(90.0, client.timeout))
    import base64
    data = ""
    for c in (r.get("content") or []):
        if c.get("type") == "image" and c.get("data"):
            data = c["data"]
            break
    if not data:
        return False
    raw = base64.b64decode(data)
    tmp = out_png + ".raw.png"
    os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
    with open(tmp, "wb") as f:
        f.write(raw)
    try:
        if Image:
            im = Image.open(tmp).convert("RGB")
            # 捕获背景是统一灰；按四角颜色算内容 bbox，裁掉四周空白
            bg = im.getpixel((1, 1))
            bg_im = Image.new("RGB", im.size, bg)
            bbox = ImageChops.difference(im, bg_im).getbbox()
            if bbox:
                pad = 28
                bbox = (max(0, bbox[0] - pad), max(0, bbox[1] - pad),
                        min(im.width, bbox[2] + pad), min(im.height, bbox[3] + pad))
                im = im.crop(bbox)
            im.save(out_png)
            im.close()
            try:
                os.remove(tmp)
            except OSError:
                pass
            return True
        shutil.move(tmp, out_png)
        return True
    except Exception:                                    # noqa: BLE001
        try:
            shutil.move(tmp, out_png)
            return True
        except Exception:                                # noqa: BLE001
            return False


# ============================================================
# 几何 → BOM 行
# ============================================================

def _dims_of(m: dict) -> Tuple[float, float, float]:
    b = m.get("bounds") or {}
    lo, hi = b.get("min") or [0, 0, 0], b.get("max") or [0, 0, 0]
    return tuple(max(0.0, float(hi[i]) - float(lo[i])) for i in range(3))  # type: ignore


def _bbox_of(ms: Iterable[dict]) -> dict:
    los = [float(x) for m in ms for x in (m.get("bounds") or {}).get("min", [0, 0, 0])]
    his = [float(x) for m in ms for x in (m.get("bounds") or {}).get("max", [0, 0, 0])]
    if not los:
        return {"min": [0, 0, 0], "max": [0, 0, 0]}
    return {"min": [min(los[0::3]), min(los[1::3]), min(los[2::3])],
            "max": [max(his[0::3]), max(his[1::3]), max(his[2::3])]}


def _cluster(ms: List[dict], gap: float = 50.0) -> List[List[dict]]:
    """按包围盒邻接聚类：同一装配体里的部件接触/邻近，不同视图副本相距很远。"""
    n = len(ms)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        a = ms[i].get("bounds") or {}
        for j in range(i + 1, n):
            b = ms[j].get("bounds") or {}
            if all(float(a["min"][k]) - gap <= float(b["max"][k])
                   and float(b["min"][k]) - gap <= float(a["max"][k]) for k in range(3)):
                union(i, j)
    groups: Dict[int, List[dict]] = {}
    for i, m in enumerate(ms):
        groups.setdefault(find(i), []).append(m)
    return sorted(groups.values(), key=lambda g: (-len(g), -_volume(_bbox_of(g))[0]))


def _volume(b: dict) -> Tuple[float, float, float]:
    lo, hi = b.get("min") or [0, 0, 0], b.get("max") or [0, 0, 0]
    return tuple(max(0.0, float(hi[i]) - float(lo[i])) for i in range(3))  # type: ignore


def _role_and_name(dims: Tuple[float, float, float], centroid: List[float],
                   cluster_box: dict, triangles: int) -> str:
    """按包围盒形状 + 相对位置给几何角色名。只做结构性命名，不猜材质/牌号。"""
    t, w, h = sorted(dims)                         # 厚 / 中 / 长
    box = cluster_box or {}
    lo = box.get("min") or [0, 0, 0]
    hi = box.get("max") or [0, 0, 0]
    gy = max(1.0, float(hi[1]) - float(lo[1]))
    gz = max(1.0, float(hi[2]) - float(lo[2]))
    y = (float(centroid[1]) - float(lo[1])) / gy if len(centroid) > 1 else 0.5
    z = (float(centroid[2]) - float(lo[2])) / gz if len(centroid) > 2 else 0.5

    # 细长竖条（床头软包木条/格栅）
    if 25 <= t <= 45 and h <= 800 and (w >= 50 or h >= 350) and w <= 200:
        return "床头竖条" if y > 0.55 else "竖条"
    # 小截面短柱（脚柱/连接柱）
    if max(dims) <= 260 and t <= 65:
        if z < 0.25 and max(dims) <= 220:
            return "脚柱"
        return "连接件"
    # 薄板（饰面/背板/竖板）
    if t <= 10 and h >= 400:
        return "床头竖板" if y > 0.55 else "薄板"
    # 长条板（侧边梁/横档/床头侧板）
    if t <= 30 and h >= 400:
        if w <= 100:
            return "横档"
        if w <= 320:
            if h >= 1700:
                return "床侧边梁"
            if h >= 1000:
                return "床架横板"
            if z > 0.75:
                return "床头顶板" if y > 0.55 else "顶板"
            if z < 0.2:
                return "底板"
            if y > 0.55:
                return "床头侧板"
            return "床侧边梁"
        return "长条板"
    # 大面床板/台面
    if t >= 28 and ((w >= 400 and h >= 900) or (w >= 250 and h >= 1500)):
        return "床板"
    # 宽而短的横梁（1500×240×50）
    if t >= 28 and h >= 1000 and w <= 300:
        return "床头横梁" if y > 0.55 else "横梁"
    # 一般板件（800×250×18 这类床头侧板也在此）
    if t <= 60 and w >= 200 and h >= 300:
        if z > 0.75:
            return "顶板"
        if z < 0.2:
            return "底板"
        if y > 0.55:
            return "床头侧板"
        return "板件"
    return "三维实体"
    return "三维实体"


def _group_rows(ms: List[dict], cluster_box: dict, start_no: int = 1,
                drawing_no: str = "") -> List[dict]:
    groups: Dict[tuple, List[dict]] = {}
    for m in ms:
        d = _dims_of(m)
        mesh = m.get("mesh") or {}
        # 按实际包围盒尺寸分族；同尺寸即同部件，数量累加（三角面数可能是
        # 同部件的圆角/封边实现差异，不能因此拆成两行）
        key = (round(d[0], 1), round(d[1], 1), round(d[2], 1))
        groups.setdefault(key, []).append(m)
    rows = []
    idx = start_no
    for key, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), -max(_dims_of(kv[1][0])))):
        m0 = items[0]
        d = _dims_of(m0)
        mesh = m0.get("mesh") or {}
        centroid = mesh.get("centroid") or [0, 0, 0]
        role = _role_and_name(d, centroid, cluster_box, int(mesh.get("triangles") or 0))
        spec = "%g×%g×%g" % (round(max(d), 1), round(sorted(d)[1], 1), round(min(d), 1))
        qty = len(items)
        # 17/18mm 板件按板件；小连接件按外购通用件，实际物料仍由现有词典/规则补
        is_small = max(d) <= 260 and min(d) <= 65
        row = {
            "name": role,
            "spec": spec,
            "qty": qty,
            "unit": "件",
            "material": "",
            "category": "五金/连接件" if is_small else "板件",
            "make_type": "外购" if is_small else "自制",
            "drawing_no": drawing_no,
            "part_no": "3D-%03d" % idx,
            "remark": "OpenCADStudio 三维实体量测：%d 件；包围盒 %s" % (qty, spec),
            "geo_src": "solid3d",
            "_src": "solid3d",
            "qty_pending": False,
            "solid_roles": role,
        }
        rows.append(row)
        idx += 1
    return rows


# ============================================================
# 对外入口
# ============================================================

def _count_3d_solids(doc) -> int:
    """统计已解析文档中的 3DSOLID；供 raw/doc 两条快路径共用。"""
    n = sum(1 for e in doc.modelspace() if e.dxftype() == "3DSOLID")
    try:
        for lay in doc.layouts:
            if lay.name.lower() == "model":
                continue
            n += sum(1 for e in lay if e.dxftype() == "3DSOLID")
    except Exception:                                # noqa: BLE001
        pass
    return int(n)


def has_3d_solids(path: str, dxf_path: str = "", raw: Optional[dict] = None,
                  doc: Any = None) -> bool:
    """快速判断是否有 3DSOLID；结果按源文件 mtime 缓存。

    raw 已由 read_cad 解析过时直接读 raw["has_3d_solids"]（解析阶段一次遍历的派生事实），
    不再为了布尔判断重新 readfile 整份 DXF。
    doc 已由出图侧共享时直接扫这份已解析文档，同样不重复读文件。
    """
    if not path:
        return False
    if raw is not None:
        if "has_3d_solids" in raw:
            return bool(raw.get("has_3d_solids"))
        if "solid3d_count" in raw:
            return bool(raw.get("solid3d_count"))
    if doc is not None:
        try:
            return _count_3d_solids(doc) > 0
        except Exception:                                # noqa: BLE001
            pass
    sig = _file_sig(path)
    with _LOCK:
        hit = _SOLID_FLAG_CACHE.get(sig)
        if hit is not None:
            return bool(hit[1])
    try:
        import ezdxf
        from backend.cad_dxf import resolve_dxf
        dxf = dxf_path or resolve_dxf(path)
        if not dxf or not os.path.isfile(dxf):
            return False
        doc = ezdxf.readfile(dxf)
        n = _count_3d_solids(doc)
        with _LOCK:
            _SOLID_FLAG_CACHE[sig] = (time.time(), int(n))
        return n > 0
    except Exception:                                    # noqa: BLE001
        return False


def extract(path: str, drawing_no: str = "", capture: bool = True,
            timeout: float = 90.0, target_dims: Optional[List[float]] = None) -> Optional[dict]:
    """读取三维实体并生成 BOM 几何行；失败返回 None（不阻断旧链路）。

    target_dims: 标题栏总宽/深/高（mm）；不传时从 OCS 的 MText/Text 里找
    `1500W*250D*828H`。B12217 的 DWG 里同时有床架和床头柜，按尺寸选簇，
    避免「谁实体多就选谁」把床架当床头柜。
    """
    exe = find_open_cad_studio()
    if not exe or not path or not os.path.isfile(path):
        return None
    cf = _cache_file(path, "_measure.json")
    with _LOCK:
        if os.path.isfile(cf):
            try:
                with open(cf, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if cached.get("_src_sig") == _file_sig(path):
                    return cached
            except Exception:                            # noqa: BLE001
                pass
    client = _MCPClient(exe, timeout=timeout)
    t0 = time.time()
    try:
        client.start()
        sess = _open_session(client, path)
        handles = _query_solids(client, sess)
        measurements = _measure(client, sess, handles)
        if not target_dims:
            try:
                target_dims = _parse_target_dims(_query_texts(client, sess))
            except Exception:                              # noqa: BLE001
                target_dims = []
        sheet = _sheet_cache(path)
        if capture and not (os.path.isfile(sheet)
                            and os.path.getmtime(sheet) >= os.path.getmtime(path)):
            try:
                _capture_sheet(client, sess, sheet)
            except Exception:                            # noqa: BLE001
                pass
        # 退化实体（0 体积/0 尺寸）不进行聚类，避免 43 个空实体把坐标原点拉成一大簇
        valid = []
        for m in measurements:
            d = _dims_of(m)
            mesh = m.get("mesh") or {}
            if max(d) <= 0.2 or float(mesh.get("volume") or 0) <= 0:
                continue
            valid.append(m)
        clusters = _cluster(valid) if valid else []
        selected = _pick_cluster(clusters, list(target_dims or []))
        cbox = _bbox_of(selected)
        rows = _group_rows(selected, cbox, drawing_no=drawing_no) if selected else []
        meta = {
            "reader": "OpenCADStudio %s" % (_OCS_VERSION_CACHE.get(exe) or ""),
            "solid_count": len(measurements),
            "valid_count": len(valid),
            "cluster_count": len(clusters),
            "selected_cluster_solids": len(selected),
            "selected_cluster_bounds": cbox,
            "target_dims": list(target_dims or []),
            "clusters": [{"n": len(g), "bounds": _bbox_of(g)} for g in clusters[:8]],
            "rows": rows,
            "preview_png": sheet if os.path.isfile(sheet) else "",
            "measure_json": cf,
            "_src_sig": _file_sig(path),
            "elapsed_s": round(time.time() - t0, 2),
        }
        with _LOCK:
            _MEASURE_CACHE[cf] = meta
        try:
            with open(cf, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False)
        except Exception:                                # noqa: BLE001
            pass
        return meta
    except Exception as e:                                # noqa: BLE001
        print("[三维实体] OpenCADStudio 读取失败（不阻断）：%s: %s"
              % (type(e).__name__, str(e)[:160]))
        return None
    finally:
        client.close()


def render_sheet(path: str, out_png: str, log=None) -> Optional[dict]:
    """渲染整张图纸（图框 + 视图 + 三维模型），供前端预览。

    优先用 `extract` 已经抓过的缓存图；没有再启一次 MCP。
    """
    if not path or not os.path.isfile(path) or not find_open_cad_studio():
        return None
    sheet = _sheet_cache(path)
    if not (os.path.isfile(sheet) and os.path.getmtime(sheet) >= os.path.getmtime(path)):
        exe = find_open_cad_studio()
        client = _MCPClient(exe, timeout=90.0)
        try:
            client.start()
            sess = _open_session(client, path)
            if not _capture_sheet(client, sess, sheet):
                return None
        except Exception as e:                            # noqa: BLE001
            if log is not None:
                log.append("[cad] 三维预览渲染失败（%s: %s）→ 沿用旧链路"
                           % (type(e).__name__, str(e)[:100]))
            return None
        finally:
            client.close()
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
        shutil.copyfile(sheet, out_png)
        from PIL import Image
        with Image.open(out_png) as im:
            w, h = im.size
        return {"index": 0, "file": out_png, "w": w, "h": h,
                "name": "三维视图（OpenCADStudio）", "drawing_no": ""}
    except Exception as e:                                # noqa: BLE001
        if log is not None:
            log.append("[cad] 三维预览拷贝失败（%s: %s）" % (type(e).__name__, str(e)[:80]))
        return None
