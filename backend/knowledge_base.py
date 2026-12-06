# -*- coding: utf-8 -*-
"""知识库：DINOv2 图像向量 + FAISS 检索。

定位：只做「图纸图片知识库」这一件事——
  · 扫描历史解析结果里的预览图（pdf_img / dwg_img/frames）和 uploads 里的图片；
  · 手工上传的图片落到 data/knowledge_base/uploads，和历史上传图一起进索引；
  · 用 DINOv2 ViT-S/14 提 384 维特征，FAISS IndexFlatIP 做余弦检索，返回 Top3。

模型与缓存都放在项目内 data/knowledge_base，不污染全局 Torch 缓存：
  torch_hub/dinov2        DINOv2 仓库（git clone，缺失时自动 clone）
  torch_hub/checkpoints   官方 dinov2_vits14 权重（84MB）
  index.json              元数据（id / 路径 / 来源 / 图纸名）
  vectors.npy             与 index.json 的 entries 顺序一一对应的 L2 归一化向量
  uploads/                手工上传原图
  thumbs/                 列表缩略图

设计约束：
  · 索引构建放后台线程，HTTP 只轮询状态，避免重建时把 8011 卡死；
  · 前端只渲染，不算相似度、不拼接模型路径；
  · 模型缺失/权重下载失败都返回可执行的错误，不静默降级成假检索。
"""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import warnings
from datetime import datetime

import numpy as np
from PIL import Image, ImageOps

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KB_ROOT = os.path.join(PROJECT_ROOT, "data", "knowledge_base")
UPLOAD_DIR = os.path.join(KB_ROOT, "uploads")
THUMB_DIR = os.path.join(KB_ROOT, "thumbs")
TORCH_HUB_DIR = os.path.join(KB_ROOT, "torch_hub")
DINOV2_REPO = os.path.join(TORCH_HUB_DIR, "dinov2")
INDEX_PATH = os.path.join(KB_ROOT, "index.json")
VECTORS_PATH = os.path.join(KB_ROOT, "vectors.npy")

MODEL_NAME = "dinov2_vits14"
MODEL_LABEL = "DINOv2 ViT-S/14"
DIM = 384
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MIN_W, MIN_H = 320, 240

_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)

_LOCK = threading.RLock()
_MODEL_LOCK = threading.Lock()
_MODEL = None
_CACHE = {"mtime": None, "entries": [], "vectors": None}
_STATE = {
    "building": False,
    "processed": 0,
    "total": 0,
    "error": "",
    "started_at": "",
    "finished_at": "",
}


class KBError(RuntimeError):
    """可直接翻译成 HTTP 400/503 的业务错误。"""


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ensure_dirs():
    for d in (KB_ROOT, UPLOAD_DIR, THUMB_DIR, TORCH_HUB_DIR):
        os.makedirs(d, exist_ok=True)


def _result_root():
    from common import app_config
    return str(app_config.result_root() or "").strip()


def _upload_root():
    from common import app_config
    return str(app_config.upload_dir() or "").strip()


def _real(path):
    return os.path.realpath(os.path.abspath(path))


def _is_inside(path, root):
    if not root:
        return False
    try:
        p, r = _real(path), _real(root)
    except (OSError, ValueError):
        return False
    return p == r or p.startswith(r + os.sep)


def _img_ok(path, strict=True):
    """过滤图标、缩略图、损坏图；历史预览图必须够大才进知识库。
    手工上传是用户明确要入库的图，只要求能打开，不按历史图尺寸阈值丢弃。
    """
    try:
        if strict and os.path.getsize(path) < 8 * 1024:
            return False
        with Image.open(path) as im:
            w, h = im.size
        return (w >= MIN_W and h >= MIN_H) if strict else (w > 1 and h > 1)
    except Exception:                                            # noqa: BLE001
        return False


def _entry_id(path):
    st = os.stat(path)
    key = "%s|%s|%s" % (_real(path), st.st_size, st.st_mtime_ns)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _source_of(path):
    if _is_inside(path, UPLOAD_DIR):
        return "manual"
    if _is_inside(path, _upload_root()):
        return "upload"
    return "history"


def _drawing_name(path):
    if _is_inside(path, UPLOAD_DIR):
        return _manual_display_stem(path)
    result_root = _result_root()
    if result_root and _is_inside(path, result_root):
        rel = os.path.relpath(path, result_root)
        first = rel.split(os.sep)[0]
        if first.lower().endswith("解析结果"):
            return first[:-4].strip() or first
        return os.path.splitext(os.path.basename(path))[0]
    return os.path.splitext(os.path.basename(path))[0]


def _manual_display_stem(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    # 手工上传落盘名：manual_<内容hash16>__<原文件名>；重建索引后仍能还原展示名。
    m = re.match(r"^manual_[0-9a-f]{16}__", stem)
    return stem[m.end():] if m else stem


def _image_label(path):
    if _is_inside(path, UPLOAD_DIR):
        return _manual_display_stem(path)
    name = os.path.basename(path)
    stem = os.path.splitext(name)[0]
    low = name.lower()
    if low.startswith("page_"):
        try:
            return "第 %d 页" % (int(stem.split("_")[-1]) + 1)
        except ValueError:
            return stem
    if "dwg_img" in path.replace("/", os.sep):
        return "图框 · %s" % stem
    return stem


def _meta_for(path, source=None, display_name=None, category="", category_code=""):
    rid = _entry_id(path)
    shown = str(display_name or "").strip()
    return {
        "id": rid,
        "path": _real(path),
        "name": shown or os.path.basename(path),
        "label": shown or _image_label(path),
        "drawing_name": shown or _drawing_name(path),
        "source": source or _source_of(path),
        "category": str(category or "").strip()[:40],
        "category_code": str(category_code or "").strip()[:40],
        "size": os.path.getsize(path),
        "mtime": datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M:%S"),
        "image_url": "/api/kb/image/%s" % rid,
        "thumb_url": "/api/kb/image/%s?thumb=1" % rid,
    }


def _scan_candidates():
    """历史预览图 + uploads 图片 + 手工上传；同一路径只收一次。"""
    roots = []
    result_root = _result_root()
    upload_root = _upload_root()
    if result_root and os.path.isdir(result_root):
        roots.append((result_root, "history"))
    if upload_root and os.path.isdir(upload_root):
        roots.append((upload_root, "upload"))
    if os.path.isdir(UPLOAD_DIR):
        roots.append((UPLOAD_DIR, "manual"))

    seen, out = set(), []
    for root, source in roots:
        for dirpath, _dirnames, filenames in os.walk(root):
            low = dirpath.replace("/", os.sep).lower()
            for fn in filenames:
                if not fn.lower().endswith(IMAGE_EXT):
                    continue
                if source == "history":
                    # 历史结果只收 PDF 页图与 DWG 图框；根目录/其他截图不进知识库。
                    if "pdf_img" not in low and "dwg_img" not in low:
                        continue
                    if "dwg_img" in low and "frames" not in low:
                        continue
                path = os.path.join(dirpath, fn)
                rp = _real(path)
                if rp in seen or not _img_ok(path, strict=(source != "manual")):
                    continue
                seen.add(rp)
                out.append((path, source or _source_of(path)))
    out.sort(key=lambda x: os.path.getmtime(x[0]), reverse=True)
    return out


def _load_index(force=False):
    global _CACHE
    with _LOCK:
        if not os.path.isfile(INDEX_PATH) or not os.path.isfile(VECTORS_PATH):
            _CACHE = {"mtime": None, "entries": [], "vectors": None}
            return _CACHE
        mtime = os.path.getmtime(INDEX_PATH)
        if not force and _CACHE.get("mtime") == mtime and _CACHE.get("vectors") is not None:
            return _CACHE
        try:
            with open(INDEX_PATH, "r", encoding="utf-8") as f:
                meta = json.load(f)
            vectors = np.load(VECTORS_PATH).astype("float32")
            entries = meta.get("entries") or []
            if len(entries) != len(vectors):
                raise KBError("索引元数据与向量数量不一致，请重建索引")
            _CACHE = {"mtime": mtime, "entries": entries, "vectors": vectors}
        except Exception as exc:                                 # noqa: BLE001
            raise KBError("读取知识库索引失败：%s" % exc)
        return _CACHE


def _atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _atomic_write_vectors(path, arr):
    tmp = path + ".tmp.npy"
    np.save(tmp, arr.astype("float32"))
    os.replace(tmp, path)


def _save_index(entries, vectors):
    _ensure_dirs()
    _atomic_write_vectors(VECTORS_PATH, vectors)
    _atomic_write_json(INDEX_PATH, {
        "version": 1,
        "model": MODEL_LABEL,
        "model_key": MODEL_NAME,
        "dim": DIM,
        "built_at": _now(),
        "count": len(entries),
        "entries": entries,
    })
    with _LOCK:
        _CACHE = {"mtime": os.path.getmtime(INDEX_PATH),
                  "entries": entries, "vectors": np.asarray(vectors, dtype="float32")}


def _set_state(**kw):
    with _LOCK:
        _STATE.update(kw)


def _status_payload():
    with _LOCK:
        state = dict(_STATE)
    try:
        idx = _load_index()
        entries = idx["entries"]
        vectors = idx["vectors"]
    except KBError:
        entries, vectors = [], None
    manual = sum(1 for e in entries if e.get("source") == "manual")
    history = sum(1 for e in entries if e.get("source") == "history")
    upload = sum(1 for e in entries if e.get("source") == "upload")
    return {
        "ok": not state.get("error"),
        "engine": "DINOv2 + FAISS",
        "model": MODEL_LABEL,
        "dim": DIM,
        "count": len(entries),
        "history_count": history,
        "manual_count": manual,
        "upload_count": upload,
        "built_at": (json.load(open(INDEX_PATH, encoding="utf-8")).get("built_at", "")
                     if os.path.isfile(INDEX_PATH) else ""),
        "building": bool(state.get("building")),
        "processed": int(state.get("processed") or 0),
        "total": int(state.get("total") or 0),
        "error": state.get("error") or "",
        "started_at": state.get("started_at") or "",
        "finished_at": state.get("finished_at") or "",
        "vector_backend": "faiss.IndexFlatIP",
        "vector_dim": int(vectors.shape[1]) if vectors is not None and vectors.size else DIM,
    }


def _torch_available():
    import importlib.util
    return importlib.util.find_spec("torch") is not None


def _ensure_repo():
    if os.path.isfile(os.path.join(DINOV2_REPO, "hubconf.py")):
        return DINOV2_REPO
    _ensure_dirs()
    if not shutil.which("git"):
        raise KBError("未找到 git，无法下载 DINOv2 仓库；请先安装 git 或手动放置 %s" % DINOV2_REPO)
    try:
        subprocess.run(
            ["git", "clone", "--depth", "1",
             "https://github.com/facebookresearch/dinov2.git", DINOV2_REPO],
            check=True, timeout=300,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception as exc:                                     # noqa: BLE001
        raise KBError("下载 DINOv2 仓库失败：%s" % exc)
    return DINOV2_REPO


def _load_model():
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        if not _torch_available():
            raise KBError("未安装 torch，请先执行：pip install torch --index-url https://download.pytorch.org/whl/cpu")
        import torch
        torch.hub.set_dir(TORCH_HUB_DIR)
        torch.set_num_threads(max(1, min(8, os.cpu_count() or 1)))
        repo = _ensure_repo()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            model = torch.hub.load(
                repo, MODEL_NAME, source="local", trust_repo=True, verbose=False,
            )
        model.eval()
        _MODEL = model
        return model


def _trim_border(im, tol=16, pad=0.02):
    """裁掉接近纯色的外边框。

    图库里的产品图大多是白底大片留白，整图 resize 后主体只占中间一小块，
    特征会被白边稀释（2026-11-27 用户实报「同款沙发相似度才 77%」）。
    做法：四角取样估背景色 → 向量化比较求内容包围盒 → 外扩 2% 裁切。
    """
    try:
        arr = np.asarray(im.convert("RGB"), dtype=np.int16)
        h, w, _ = arr.shape
        if h < 32 or w < 32:
            return im
        corners = np.array([arr[0, 0], arr[0, w - 1], arr[h - 1, 0], arr[h - 1, w - 1]])
        bg = corners.mean(axis=0)
        diff = np.abs(arr - bg).max(axis=2) > tol
        rows = np.where(diff.any(axis=1))[0]
        cols = np.where(diff.any(axis=0))[0]
        if not len(rows) or not len(cols):
            return im
        top, bottom = int(rows[0]), int(rows[-1]) + 1
        left, right = int(cols[0]), int(cols[-1]) + 1
        # 裁得太狠说明"背景色"判断不可靠（比如整图都是场景），宁可不动
        if (right - left) < w * 0.2 or (bottom - top) < h * 0.2:
            return im
        dx, dy = int((right - left) * pad), int((bottom - top) * pad)
        box = (max(0, left - dx), max(0, top - dy), min(w, right + dx), min(h, bottom + dy))
        if box[2] - box[0] < w * 0.15 or box[3] - box[1] < h * 0.15:
            return im
        return im.crop(box)
    except Exception:                                        # noqa: BLE001
        return im


def _center_crop(im, ratio=0.78):
    """取中心 78%：实景拍摄的图四周是窗/墙/地板，压掉它们让主体占比接近产品图。"""
    w, h = im.size
    cw, ch = int(w * ratio), int(h * ratio)
    return im.crop(((w - cw) // 2, (h - ch) // 2, (w + cw) // 2, (h + ch) // 2))


_REMBG_SESSION = None
_REMBG_FAILED = False


def _cutout(im):
    """rembg 抠出主体 → 贴纯白底。

    只用于**上传的查询图**：实景照里的窗、墙、地板是真实场景，不是产品的一部分，
    留在特征里会把同款产品拉到八十多分。抠掉后主体与库里的白底产品图口径一致。
    库里的图不动、索引不重建；rembg 缺失时返回 None，由调用方回退。
    """
    global _REMBG_SESSION, _REMBG_FAILED
    if _REMBG_FAILED:
        return None
    try:
        from rembg import new_session, remove
        if _REMBG_SESSION is None:
            _REMBG_SESSION = new_session("u2netp")   # 轻量版 4.7MB，主体级抠图够用；u2net 176MB 下不动
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        out = remove(buf.getvalue(), session=_REMBG_SESSION, post_process_mask=True)
        cut = Image.open(io.BytesIO(out)).convert("RGBA")
        if not cut.size[0] or not cut.size[1]:
            return None
        bg = Image.new("RGB", cut.size, (255, 255, 255))
        bg.paste(cut, mask=cut.split()[-1])
        return bg
    except Exception as exc:                                 # noqa: BLE001
        _REMBG_FAILED = True
        print("[kb] rembg 不可用，回退中心裁剪：%s" % exc)
        return None


def _prepare_image(source, size=224, view="raw"):
    """统一预处理：EXIF 转正 → 按 view 归一化 → 等比缩放 + 中心裁方 → ImageNet 标准化。

    view:
      raw    原样（兼容旧调用）
      trim   先裁纯色边框（产品图/白底图）
      center 先取中心 78%（实景照片，压掉四周环境）
    """
    if isinstance(source, (bytes, bytearray)):
        im = Image.open(io.BytesIO(source))
    else:
        im = Image.open(source)
    im = ImageOps.exif_transpose(im).convert("RGB")
    if view == "trim":
        im = _trim_border(im)
    elif view == "center":
        im = _center_crop(im)
    elif view == "cutout":
        im = _cutout(im) or _center_crop(im)
    w, h = im.size
    scale = max(size / max(1, w), size / max(1, h))
    im = im.resize((max(size, int(round(w * scale))), max(size, int(round(h * scale)))),
                   Image.LANCZOS)
    w, h = im.size
    left, top = (w - size) // 2, (h - size) // 2
    im = im.crop((left, top, left + size, top + size))
    arr = np.asarray(im, dtype=np.float32) / 255.0
    arr = (arr - _MEAN) / _STD
    return arr.transpose(2, 0, 1)


def _embed_paths(paths, batch=8):
    """批量提特征，返回 (归一化向量 ndarray, 失败列表)。"""
    import torch
    model = _load_model()
    vectors, errors = [], []
    for i in range(0, len(paths), batch):
        chunk = paths[i:i + batch]
        try:
            arr = np.stack([_prepare_image(p, view="trim") for p in chunk]).astype("float32")
            with torch.inference_mode():
                out = model(torch.from_numpy(arr))
                if isinstance(out, dict):
                    out = out.get("x_norm_clstoken") or out.get("x")
                if isinstance(out, (tuple, list)):
                    out = out[0]
                out = torch.nn.functional.normalize(out.float(), dim=-1)
            vectors.append(out.cpu().numpy().astype("float32"))
        except Exception as exc:                                 # noqa: BLE001
            # 单张坏图不拖垮整批：逐张重试，失败的记录后跳过。
            for p in chunk:
                try:
                    arr = np.stack([_prepare_image(p, view="trim")]).astype("float32")
                    with torch.inference_mode():
                        out = model(torch.from_numpy(arr))
                        if isinstance(out, dict):
                            out = out.get("x_norm_clstoken") or out.get("x")
                        if isinstance(out, (tuple, list)):
                            out = out[0]
                        out = torch.nn.functional.normalize(out.float(), dim=-1)
                    vectors.append(out.cpu().numpy().astype("float32"))
                except Exception as one:                          # noqa: BLE001
                    errors.append({"path": p, "error": str(one)[:160]})
        with _LOCK:
            _STATE["processed"] = min(len(paths), i + len(chunk))
    return (np.concatenate(vectors, axis=0) if vectors else np.zeros((0, DIM), "float32")), errors


def _build_worker():
    try:
        _set_state(building=True, processed=0, total=0, error="",
                   started_at=_now(), finished_at="")
        _load_model()
        candidates = _scan_candidates()
        _set_state(total=len(candidates))
        if not candidates:
            _save_index([], np.zeros((0, DIM), "float32"))
            _set_state(building=False, finished_at=_now())
            return
        paths = [p for p, _ in candidates]
        vectors, errors = _embed_paths(paths)
        # 重建时保留手工赋过的类型：类别是用户元数据，不该被重新提特征冲掉。
        try:
            old_entries = _load_index()["entries"]
        except KBError:
            old_entries = []
        old_by_path = {_real(e.get("path") or ""): e for e in old_entries if e.get("path")}
        entries = []
        vec_rows = []
        for (path, source), vec in zip(candidates, vectors):
            old = old_by_path.get(_real(path)) or {}
            entries.append(_meta_for(path, source=source,
                                     category=old.get("category", ""),
                                     category_code=old.get("category_code", "")))
            vec_rows.append(vec)
        _save_index(entries, np.asarray(vec_rows, dtype="float32"))
        with _LOCK:
            _STATE.update({
                "building": False,
                "processed": len(entries),
                "total": len(candidates),
                "finished_at": _now(),
                "error": ("%d 张图片提取失败，已跳过" % len(errors)) if errors else "",
            })
            if errors:
                _STATE["last_errors"] = errors[:20]
    except Exception as exc:                                     # noqa: BLE001
        with _LOCK:
            _STATE.update({"building": False, "error": str(exc)[:300],
                           "finished_at": _now()})


def start_rebuild(force=False):
    with _LOCK:
        if _STATE.get("building"):
            return False
        if not force:
            try:
                idx = _load_index()
                if idx["entries"]:
                    return False
            except KBError:
                pass
        _STATE.update({"building": True, "processed": 0, "total": 0,
                       "error": "", "started_at": _now(), "finished_at": ""})
    threading.Thread(target=_build_worker, name="kb-build", daemon=True).start()
    return True


def status(auto_start=False):
    """索引状态。

    ★ 2026-11-27（用户口径「向量库不应该启动服务就重建，数据都该早就建进去」）：
      默认**不再自动重建**。索引是增量维护的（新增图进库即入库，见 ingest_paths），
      只有显式点「重建索引」（POST /api/kb/rebuild）才会全量重扫。
    """
    payload = _status_payload()
    if (auto_start and not payload["count"] and not payload["building"]
            and not payload["error"] and not payload.get("built_at")):
        start_rebuild()
        payload = _status_payload()
    return payload


def _faiss_index(vectors):
    import faiss
    index = faiss.IndexFlatIP(int(vectors.shape[1]))
    if len(vectors):
        index.add(np.ascontiguousarray(vectors.astype("float32")))
    return index


def _query_vectors(image_bytes):
    """上传图提**两个视图**的向量：抠图白底（rembg，彻底去掉窗/墙/地板）+ 中心裁剪兜底。

    只处理上传的那张，库图与索引完全不重建。两个视图各自检索、候选取最高分：
    抠图成功时同款与白底产品图的分数会明显走高；rembg 不可用时还能靠中心裁剪兜住。
    """
    import torch
    model = _load_model()
    views = [_prepare_image(image_bytes, view="cutout"),
             _prepare_image(image_bytes, view="center")]
    arr = np.stack(views).astype("float32")
    with torch.inference_mode():
        out = model(torch.from_numpy(arr))
        if isinstance(out, dict):
            out = out.get("x_norm_clstoken") or out.get("x")
        if isinstance(out, (tuple, list)):
            out = out[0]
        out = torch.nn.functional.normalize(out.float(), dim=-1)
    return out.cpu().numpy().astype("float32")


def delete_image(image_id):
    """从知识库删除一张图：摘掉条目与其向量 → 落盘索引 → 删掉库内文件。"""
    with _LOCK:
        if _STATE.get("building"):
            raise KBError("索引构建中，请稍后再删")
        idx = _load_index()
        entries = list(idx["entries"])
        vectors = idx["vectors"]
        pos = next((i for i, e in enumerate(entries) if str(e.get("id")) == str(image_id)), None)
        if pos is None:
            raise KBError("这张图不在知识库里（可能已经删过）")
        entry = entries.pop(pos)
        if vectors is not None and len(vectors) > pos:
            vectors = np.delete(np.asarray(vectors), pos, axis=0)
        _save_index(entries, vectors)          # _LOCK 是 RLock，可重入
    # 只删知识库目录内的文件，绝不碰项目外部或用户原始图纸
    path = _real(entry.get("path") or "")
    root = _real(KB_ROOT)
    if path and path.startswith(root + os.sep) and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass
    return {"ok": True, "id": image_id, "count": len(entries),
            "name": entry.get("drawing_name") or entry.get("name") or ""}


def _public_entry(entry):
    return {k: entry.get(k) for k in
            ("id", "name", "label", "drawing_name", "source", "category", "category_code",
             "size", "mtime", "image_url", "thumb_url")}


def search(image_bytes, top_k=3, exclude_id=None, exclude_name=None):
    if not image_bytes:
        raise KBError("图片为空")
    with _LOCK:
        if _STATE.get("building"):
            raise KBError("知识库索引构建中，请稍后再检索")
    idx = _load_index()
    entries, vectors = idx["entries"], idx["vectors"]
    if not entries or vectors is None or not len(vectors):
        raise KBError("知识库还没有索引，请先点「重建索引」")
    try:
        qs = _query_vectors(image_bytes)
        index = _faiss_index(vectors)
        # 候选池要放大：过滤"自己"和"重复入库"都会吃掉名额，只取 top_k 会只剩一两条
        k = min(max(top_k * 4 + 2, top_k + 8), len(entries))
        # 多视图：同一候选取最高分（真同款在两个视图里至少有一个能对上）
        best = {}
        for qi in range(qs.shape[0]):
            scores, ids = index.search(np.ascontiguousarray(qs[qi:qi + 1]), k)
            for score, pos in zip(scores[0].tolist(), ids[0].tolist()):
                if pos < 0 or pos >= len(entries):
                    continue
                if float(score) > best.get(pos, -2.0):
                    best[pos] = float(score)
        ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)
    except KBError:
        raise
    except Exception as exc:                                     # noqa: BLE001
        raise KBError("向量检索失败：%s" % exc)
    base_name = ""
    if exclude_name:
        base_name = os.path.splitext(os.path.basename(str(exclude_name)))[0].strip().lower()

    def _collect(skip_self=True, skip_dup=True):
        out, seen = [], set()
        for pos, score in ranked:
            entry = entries[pos]
            if exclude_id and entry.get("id") == exclude_id:
                continue
            # 余弦=1.0 说明命中的就是这张图自己，查同款时无意义
            if skip_self and float(score) >= 0.9999:
                continue
            # 同一张图可能以 history/manual/upload 多份入库（路径不同、名字相同），按图名去重
            key = (str(entry.get("drawing_name") or "").strip().lower()
                   or _real(entry.get("path") or entry.get("id") or str(pos)))
            if skip_self and base_name and key == base_name:
                continue
            if skip_dup and key in seen:
                continue
            seen.add(key)
            item = _public_entry(entry)
            item["similarity"] = round(max(0.0, float(score)) * 100.0, 1)
            item["score"] = round(float(score), 4)
            out.append(item)
            if len(out) >= top_k:
                break
        return out

    results = _collect()
    if len(results) < top_k:
        # 过滤太狠（库内同图副本多 / 查询图自己也在库）时放宽，保证始终返回 top_k 条
        results = _collect(skip_self=False, skip_dup=False)[:top_k]
    return results


def _thumb_data_url(image_bytes, size=320):
    im = Image.open(io.BytesIO(image_bytes))
    im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=82)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def search_upload(file_bytes, filename=""):
    """检索接口：不写库，返回 Top3 + 查询图缩略 data URL。"""
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise KBError("图片超过 20MB，请压缩后再上传")
    try:
        data_url = _thumb_data_url(file_bytes)
    except Exception as exc:                                     # noqa: BLE001
        raise KBError("无法读取图片：%s" % exc)
    results = search(file_bytes, top_k=3, exclude_name=filename)
    # 查询图自己若也在库里（同名），排到末尾：它当然最像自己，但用户要看的是别的同款
    base = os.path.splitext(os.path.basename(str(filename or "")))[0].strip().lower()
    if base:
        results.sort(key=lambda it: 1 if str(it.get("drawing_name") or "").strip().lower() == base else 0)
    return {"ok": True, "query_name": filename or "上传图片",
            "query_preview": data_url, "results": results,
            "model": MODEL_LABEL, "engine": "DINOv2 + FAISS"}


def add_upload(file_bytes, filename="", category="", category_code=""):
    """手工上传进知识库：落盘 → 提特征 → 增量写索引 → 返回自身 + Top3 相似图。"""
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise KBError("图片超过 20MB，请压缩后再上传")
    try:
        im = Image.open(io.BytesIO(file_bytes))
        im.verify()
    except Exception as exc:                                     # noqa: BLE001
        raise KBError("无法读取图片：%s" % exc)
    _ensure_dirs()
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in IMAGE_EXT:
        ext = ".png"
    digest = hashlib.sha1(file_bytes).hexdigest()[:16]
    orig_stem = os.path.splitext(os.path.basename(filename or ""))[0]
    safe_stem = re.sub(r'[\\/:*?"<>|]+', "_", orig_stem).strip(" ._")[:60] or "手工上传图片"
    dest = os.path.join(UPLOAD_DIR, "manual_%s__%s%s" % (digest, safe_stem, ext))
    if not os.path.isfile(dest):
        with open(dest, "wb") as f:
            f.write(file_bytes)
    # ★ 2026-11-27（用户实报「上传了图片看都看不到」）：手工入库的文件如果是
    #   手机/微信里拷来的旧图，mtime 可能是几天前；图库按 mtime 倒序，新增图
    #   就被排到后面几页，看起来像没入库。这里把 mtime 固定成本次上传时间，
    #   重传同一张图也会重新置顶；索引重建后 mtime 仍保留，不会又沉下去。
    try:
        os.utime(dest, None)
    except OSError:
        pass
    try:
        # 复用建索引同一条链路（view="trim"），保证新入库的图和库里 194 张口径一致；
        # 查询图才走 rembg 抠图，两者不是一回事。
        vecs, failed = _embed_paths([dest])
        if not len(vecs):
            raise KBError("提取图片特征失败：%s" % (failed[0] if failed else "未知原因"))
        vec = np.asarray(vecs[0], dtype="float32")
    except KBError:
        raise
    except Exception as exc:                                     # noqa: BLE001
        raise KBError("提取图片特征失败：%s" % exc)
    idx = _load_index()
    entries = list(idx["entries"])
    vectors = idx["vectors"] if idx["vectors"] is not None else np.zeros((0, DIM), "float32")
    entry = _meta_for(dest, source="manual",
                      display_name=(os.path.splitext(os.path.basename(filename or ""))[0]
                                    or "手工上传图片"),
                      category=category, category_code=category_code)
    # 同名 id 已存在就替换向量；否则追加。重传未填类型时保留原有类型。
    for i, old in enumerate(entries):
        if old.get("id") == entry["id"]:
            if not entry.get("category"):
                entry["category"] = old.get("category", "")
                entry["category_code"] = old.get("category_code", "")
            entries[i] = entry
            vectors[i] = vec
            break
    else:
        entries.append(entry)
        vectors = np.vstack([vectors, vec.reshape(1, -1)]).astype("float32")
    # 手工入库只增量写索引，立即参与检索；不触发全量重建。
    _save_index(entries, vectors)
    similar = search(file_bytes, top_k=3, exclude_id=entry["id"])
    return {"ok": True, "added": _public_entry(entry), "results": similar,
            "query_preview": _thumb_data_url(file_bytes),
            "model": MODEL_LABEL, "engine": "DINOv2 + FAISS"}


def ingest_paths(paths, source="history", meta=None):
    """把若干张**新图**增量入库：提特征 → 追加到现有索引，绝不重建。

    ★ 2026-11-27（用户口径「向量库不应该启动服务就重建，数据都该早就建进去」）：
      新图纸的页图/图框一出盘就调这里入库（后台线程），
      索引里已有的路径直接跳过 —— 既不需要「重建索引」按钮，也不需要启动时重扫全库。
    返回 {ok, added, skipped, failed, count}。
    """
    out = {"ok": True, "added": 0, "skipped": 0, "failed": [], "count": 0}
    files = [p for p in (paths or []) if p and os.path.isfile(str(p))]
    if not files:
        return out
    with _LOCK:
        if _STATE.get("building"):
            out.update(ok=False, skipped=len(files))
            return out
    try:
        idx = _load_index()
        entries = list(idx["entries"])
        vectors = idx["vectors"] if idx["vectors"] is not None else np.zeros((0, DIM), "float32")
    except KBError:
        entries, vectors = [], np.zeros((0, DIM), "float32")
    known = {_real(e.get("path") or "") for e in entries if e.get("path")}
    todo = []
    for p in files:
        rp = _real(p)
        if rp in known or not _img_ok(p, strict=(source != "manual")):
            out["skipped"] += 1
            continue
        known.add(rp)
        todo.append(p)
    if not todo:
        out["count"] = len(entries)
        return out
    try:
        vecs, errors = _embed_paths(todo)
    except Exception as exc:                                     # noqa: BLE001
        out.update(ok=False, failed=[str(exc)[:120]])
        return out
    add_entries, add_vecs = [], []
    for path, vec in zip(todo, vecs):
        add_entries.append(_meta_for(path, source=source,
                                     display_name=(meta or {}).get(path, "")))
        add_vecs.append(vec)
    if add_entries:
        entries.extend(add_entries)
        vectors = np.vstack([vectors, np.asarray(add_vecs, dtype="float32")]).astype("float32")
        _save_index(entries, vectors)
    out.update(added=len(add_entries), failed=errors[:10], count=len(entries))
    return out


def ingest_paths_async(paths, source="history"):
    """后台线程入库（解析/预览出图后调用，绝不阻塞接口）。"""
    try:
        if not paths:
            return False
        threading.Thread(target=ingest_paths, args=(list(paths), source),
                         name="kb-ingest", daemon=True).start()
        return True
    except Exception:                                            # noqa: BLE001
        return False


def list_categories():
    """知识库可用的图片类型：ERP 产品类别 + 图片上已经手工标记的类型。"""
    idx = _load_index()
    out = {}
    for e in idx["entries"]:
        name = str(e.get("category") or "").strip()
        if not name:
            continue
        item = out.setdefault(name, {"name": name, "code": str(e.get("category_code") or ""), "count": 0})
        item["count"] += 1
        if not item["code"] and e.get("category_code"):
            item["code"] = str(e["category_code"])
    # ERP 产品类别（1=产品）；根节点 Fg/Pt/Rm/All Sort 不是可用类别，不放进下拉。
    try:
        from business_logic.biz_goods_sort import list_goods_sort
        payload = list_goods_sort(limit=10000)
        rows = payload.get("rows") if isinstance(payload, dict) else payload
        roots = {"fg sort", "pt sort", "rm sort", "all sort"}
        for r in rows:
            if str(r.get("fgoodstype") or "").strip().upper() != "1":
                continue
            code = str(r.get("fsortcode") or "").strip()
            name = str(r.get("fsortname") or "").strip()
            if not name or code.lower() in roots:
                continue
            item = out.setdefault(name, {"name": name, "code": code, "count": 0})
            if code and not item.get("code"):
                item["code"] = code
    except Exception:                                             # noqa: BLE001
        pass
    rows = sorted(out.values(), key=lambda x: (not bool(x.get("count")), x["name"]))
    return {"ok": True, "total": len(rows), "rows": rows}


def update_category(image_id, category="", category_code=""):
    """给已在索引里的图片改类型；只改元数据，不动向量。"""
    category = str(category or "").strip()[:40]
    category_code = str(category_code or "").strip()[:40]
    idx = _load_index()
    entries = list(idx["entries"])
    hit = None
    for e in entries:
        if e.get("id") == image_id:
            e["category"] = category
            e["category_code"] = category_code
            hit = e
            break
    if hit is None:
        raise KBError("图片不在知识库索引中")
    _save_index(entries, idx["vectors"])
    return {"ok": True, "image": _public_entry(hit)}


def list_images(offset=0, limit=12, q=""):
    idx = _load_index()
    entries = list(idx["entries"])
    if q:
        needle = str(q).strip().lower()
        entries = [e for e in entries
                   if needle in str(e.get("drawing_name") or "").lower()
                   or needle in str(e.get("name") or "").lower()
                   or needle in str(e.get("label") or "").lower()
                   or needle in str(e.get("category") or "").lower()]
    # 手工新增是追加写入的；图库按文件时间倒序展示，新增图不用重建也能在第一页看到。
    entries.sort(key=lambda e: str(e.get("mtime") or ""), reverse=True)
    total = len(entries)
    offset = max(0, int(offset or 0))
    limit = max(1, min(60, int(limit or 12)))
    rows = [_public_entry(e) for e in entries[offset:offset + limit]]
    return {"ok": True, "total": total, "offset": offset, "limit": limit, "rows": rows}


def resolve_image(image_id, thumb=False):
    idx = _load_index()
    entry = next((e for e in idx["entries"] if e.get("id") == image_id), None)
    if not entry:
        raise KBError("图片不在知识库索引中")
    path = entry.get("path") or ""
    if not os.path.isfile(path):
        raise KBError("原图不存在：%s" % path)
    # 索引文件可能被手工改过；只允许读结果目录 / uploads 目录 / 手工上传目录。
    roots = [r for r in (_result_root(), _upload_root(), UPLOAD_DIR) if r]
    if roots and not any(_is_inside(path, r) for r in roots):
        raise KBError("图片路径不在知识库允许目录内")
    if not thumb:
        return path
    _ensure_dirs()
    thumb_path = os.path.join(THUMB_DIR, "%s.jpg" % image_id)
    if os.path.isfile(thumb_path) and os.path.getmtime(thumb_path) >= os.path.getmtime(path):
        return thumb_path
    try:
        im = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
        im.thumbnail((520, 520), Image.LANCZOS)
        im.save(thumb_path, format="JPEG", quality=84)
        return thumb_path
    except Exception:                                            # noqa: BLE001
        return path
