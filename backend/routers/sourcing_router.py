# -*- coding: utf-8 -*-
"""以图搜同款 / 比价找货源路由（设置 → 舆情管理）。

与 web_api 主文件的其它 router「委托模式」不同：本模块只依赖
backend.biz_image_sourcing 自身，不注入主文件函数，故直接实现即可。

接口
----
GET  /api/sourcing/platforms     平台清单 + 各平台登录态
POST /api/sourcing/upload        前端上传图片 → 返回 token（搜索时只认 token，禁止任意路径）
POST /api/sourcing/login         后台线程有头打开平台登录页，等用户扫码/账密登录
GET  /api/sourcing/login-state   查询登录线程进度
POST /api/sourcing/search        按 token 对若干平台以图搜图（同步，超时受控）
GET  /api/sourcing/img           平台商品图代取（防盗链白名单）

安全边界
--------
· token 只允许 `[A-Za-z0-9._-]`，且不含 `..`/路径分隔符，搜索前再校验文件确实在图片目录内；
· 只接受图片扩展名与 ≤12MB 的文件，避免把本机任意文件喂给浏览器上传逻辑。
"""
import hashlib
import os
import re
import threading
import time
import uuid

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from urllib.parse import urlparse

import requests

try:                                                         # 可选：Scrapling 同源的 curl_cffi
    from curl_cffi import requests as curl_requests
except Exception:                                            # noqa: BLE001
    curl_requests = None

from backend import biz_image_sourcing as _S

router = APIRouter(prefix="/api/sourcing", tags=["以图搜同款"])

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_IMG_DIR = os.path.join(_ROOT, ".cache", "sourcing_imgs")
_SHOT_DIR = os.path.join(_ROOT, ".cache", "sourcing_shots")
_ALLOWED_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
_MAX_BYTES = 12 * 1024 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{5,80}$")

# platform -> {"running": bool, "started": ts, "ok":..., "secs":..., "logged_in":...}
_LOGIN = {}
_LOCK = threading.Lock()


def _img_path(token):
    token = str(token or "").strip()
    if not _TOKEN_RE.match(token) or ".." in token:
        raise HTTPException(400, "非法图片 token")
    path = os.path.abspath(os.path.join(_IMG_DIR, token))
    if not path.startswith(os.path.abspath(_IMG_DIR) + os.sep):
        raise HTTPException(400, "非法图片路径")
    if not os.path.isfile(path):
        raise HTTPException(404, "图片不存在或已清理，请重新上传")
    return path


_PLAT_CACHE = {"ts": 0.0, "items": None}
_PLAT_TTL = 30


@router.get("/platforms")
def platforms():
    # 登录态判定要读 cookie 库；面板每次打开都重算没必要，30s 内直接给上次结果。
    # 登录线程结束时清空（见 _run_login），所以刚登录完不会读到旧状态。
    now = time.time()
    if _PLAT_CACHE["items"] is not None and now - _PLAT_CACHE["ts"] < _PLAT_TTL:
        return {"ok": True, "items": _PLAT_CACHE["items"], "cached": True}
    items = []
    for key, meta in _S.PLATFORMS.items():
        st = dict(_LOGIN.get(key) or {})
        items.append({
            "key": key, "label": meta["label"], "note": meta["note"],
            "home": meta["home"], "logged_in": _S.is_logged_in(key),
            "login": st,
        })
    _PLAT_CACHE["ts"] = now
    _PLAT_CACHE["items"] = items
    return {"ok": True, "items": items}


@router.post("/upload")
async def upload(file: UploadFile = File(...)):
    name = file.filename or "image.png"
    ext = os.path.splitext(name)[1].lower()
    if ext not in _ALLOWED_EXT:
        raise HTTPException(400, "仅支持图片：%s" % ", ".join(_ALLOWED_EXT))
    data = await file.read()
    if not data:
        raise HTTPException(400, "空文件")
    if len(data) > _MAX_BYTES:
        raise HTTPException(400, "图片超过 12MB")
    os.makedirs(_IMG_DIR, exist_ok=True)
    token = hashlib.sha1(data).hexdigest()[:24] + ext
    with open(os.path.join(_IMG_DIR, token), "wb") as f:
        f.write(data)
    return {"ok": True, "token": token, "name": name, "bytes": len(data)}


def _run_login(platform):
    try:
        r = _S.open_login(platform, timeout=900)
    except Exception as e:                                   # noqa: BLE001
        r = {"ok": False, "platform": platform,
             "error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    r["logged_in"] = _S.is_logged_in(platform)
    with _LOCK:
        _LOGIN[platform] = dict(r, running=False, finished=time.time())
        _PLAT_CACHE["items"] = None   # 登录态变了，下一次请求重新算


@router.post("/login")
def login(payload: dict):
    platform = str((payload or {}).get("platform") or "").strip()
    if platform not in _S.PLATFORMS:
        raise HTTPException(400, "不支持的平台：%s" % platform)
    with _LOCK:
        st = _LOGIN.get(platform) or {}
        if st.get("running"):
            return {"ok": True, "running": True, "platform": platform,
                    "msg": "登录窗口已开着，请在弹出的浏览器里完成登录后直接关掉窗口"}
        _LOGIN[platform] = {"running": True, "started": time.time()}
    threading.Thread(target=_run_login, args=(platform,), daemon=True).start()
    return {"ok": True, "running": True, "platform": platform,
            "msg": "已弹出浏览器，登录完成后关闭该窗口即可（登录态会持久保存）"}


@router.get("/login-state")
def login_state():
    out = {}
    for key in _S.PLATFORMS:
        out[key] = {"logged_in": _S.is_logged_in(key), "job": dict(_LOGIN.get(key) or {})}
    return {"ok": True, "items": out}


# 点结果卡/结果页时不再让浏览器裸跳外链（那是无 profile 的新会话，平台必然要求重新登录），
# 改成用该平台已登录的持久化 profile 起窗口打开 —— 用户看到的是自己的登录态。
# 平台页面域名白名单：由平台清单的 hosts 派生（加平台只需改 config/sourcing_platforms.json）
_PAGE_HOSTS = tuple(sorted({h for p in _S.PLATFORMS.values() for h in (p.get("hosts") or [])})) or (
    "taobao.com", "tmall.com", "jd.com", "1688.com", "amazon.com")
_OPEN = {}


def _run_open(platform, url):
    r = _S.open_page(platform, url)
    with _LOCK:
        _OPEN[platform] = dict(r, finished=time.time())


@router.post("/open")
def open_page(payload: dict):
    payload = payload or {}
    platform = str(payload.get("platform") or "").strip()
    url = str(payload.get("url") or "").strip()
    if platform not in _S.PLATFORMS:
        raise HTTPException(400, "不支持的平台：%s" % platform)
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise HTTPException(400, "非法页面地址")
    if not any(host == h or host.endswith("." + h) for h in _PAGE_HOSTS):
        raise HTTPException(400, "只允许打开平台域名页面")
    threading.Thread(target=_run_open, args=(platform, url), daemon=True).start()
    return {"ok": True, "platform": platform,
            "msg": "已用「%s」的登录态打开窗口，无需再登录" % _S.PLATFORMS[platform]["label"]}


# 搜索改成后台任务：单平台最长 60s，同步接口会让前端干等 1~2 分钟（用户实报"交互不好"）。
# 提交即返回 job_id，前端每 2s 轮询一次，能实时看到"哪个平台在跑、哪个已出结果"。
_JOBS = {}
_JOBS_LOCK = threading.Lock()
_JOB_TTL = 900


def _kb_top3(img_path):
    """顺手查本地知识库：这张图在历史图纸库里有没有同款（Top3）。

    知识库是锦上添花：未建索引 / 正在重建 / 模型冷启动失败都不能拖垮搜同款主流程，
    异常一律收敛成 ok=False + error，前端只当附加信息展示。
    """
    try:
        from backend import knowledge_base as kb
        with open(img_path, "rb") as f:
            data = f.read()
        r = kb.search_upload(data, filename=os.path.basename(img_path))
        return {"ok": True, "results": r.get("results") or [],
                "model": r.get("model") or "", "engine": r.get("engine") or "",
                "error": ""}
    except Exception as e:                                      # noqa: BLE001
        return {"ok": False, "results": [], "model": "", "engine": "",
                "error": "%s: %s" % (type(e).__name__, str(e)[:120])}


def _run_job(job_id, path, platforms, limit, timeout):
    """平台之间并行跑：各平台 profile 相互独立，串行只是早期为省内存的保守选择。

    并发上限由 BOM_SRC_CONCURRENCY 控制（默认 2；内存紧张时设 1 退回串行）。
    知识库 Top3 与平台搜索并行；done / ok / finished 统一在全部结束后算一次，
    避免「平台先结束就置 done」把知识库结果切掉。
    """
    job = _JOBS.get(job_id)
    if not job:
        return
    try:
        conc = max(1, min(3, int(os.environ.get("BOM_SRC_CONCURRENCY", "2") or 2)))
    except Exception:                                        # noqa: BLE001
        conc = 2

    kb_evt = threading.Event()

    def _kb():
        kr = {"ok": False, "results": [], "error": "知识库检索中断"}
        try:
            kr = _kb_top3(path)
        finally:
            with _JOBS_LOCK:
                job["kb"] = dict(kr, running=False)
            kb_evt.set()

    with _JOBS_LOCK:
        job["kb"] = {"running": True, "ok": False, "results": [], "error": ""}
    threading.Thread(target=_kb, daemon=True).start()

    def _one(pf):
        with _JOBS_LOCK:
            job["state"][pf] = {"running": True, "platform": pf,
                                "label": _S.PLATFORMS[pf]["label"], "stage": "launch",
                                "items": [], "error": ""}
        try:
            r = _S.search(pf, path, limit=limit, timeout=timeout, headless=True)
        except Exception as e:                               # noqa: BLE001
            r = {"ok": False, "platform": pf, "items": [], "shot": "",
                 "error": "%s: %s" % (type(e).__name__, str(e)[:120])}
        with _JOBS_LOCK:
            job["state"][pf] = dict(r, running=False)

    if conc <= 1 or len(platforms) <= 1:
        for pf in platforms:
            _one(pf)
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=conc) as ex:
            list(ex.map(_one, platforms))

    # 平台跑完后等知识库：最多 30s，超时按跳过处理，绝不让 done 悬在半空
    if not kb_evt.wait(timeout=30):
        with _JOBS_LOCK:
            job["kb"] = {"running": False, "ok": False, "results": [],
                         "error": "知识库检索超过 30s，已跳过"}
    with _JOBS_LOCK:
        job["done"] = True
        job["ok"] = any((v or {}).get("ok") for v in job["state"].values())
        job["finished"] = time.time()


@router.post("/search")
def search(payload: dict):
    payload = payload or {}
    path = _img_path(payload.get("token"))
    platforms = [p for p in (payload.get("platforms") or [])
                 if p in _S.PLATFORMS] or ["taobao"]
    limit = max(3, min(int(payload.get("limit") or 12), 30))
    timeout = max(20, min(int(payload.get("timeout") or 60), 120))
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        for jid in [k for k, v in _JOBS.items() if time.time() - v.get("created", 0) > _JOB_TTL]:
            _JOBS.pop(jid, None)
        _JOBS[job_id] = {"job_id": job_id, "created": time.time(), "done": False, "ok": False,
                         "state": {}, "platforms": platforms}
    threading.Thread(target=_run_job, args=(job_id, path, platforms, limit, timeout),
                     daemon=True).start()
    return {"ok": True, "job_id": job_id, "platforms": platforms}


@router.get("/job")
def job(job_id: str):
    j = _JOBS.get(str(job_id or "").strip())
    if not j:
        raise HTTPException(404, "任务不存在或已过期（15 分钟清理）")
    return j


@router.get("/shot")
def shot(token: str):
    """结果页截图（headless 会留一张，供页面内预览平台原貌）。"""
    token = str(token or "").strip()
    if not _TOKEN_RE.match(token) or ".." in token or "/" in token or "\\" in token:
        raise HTTPException(400, "非法截图 token")
    path = os.path.abspath(os.path.join(_SHOT_DIR, token))
    if not path.startswith(os.path.abspath(_SHOT_DIR) + os.sep):
        raise HTTPException(400, "非法截图路径")
    if not os.path.isfile(path):
        raise HTTPException(404, "截图不存在或已清理")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})


# 平台商品图有防盗链（直接 <img> 拉 alicdn 会 403/空白），由后端代取并回传。
# 只允许平台图片域名，避免把该接口变成任意 URL 代理（SSRF）；域名由平台清单派生。
_FALLBACK_IMG_HOSTS = (
    ".alicdn.com", ".taobao.com", ".tmall.com", ".jd.com", ".360buyimg.com",
    ".1688.com", ".amazon.com", ".media-amazon.com", ".ssl-images-amazon.com",
)
_IMG_HOST_SUFFIX = tuple(sorted(
    set(_FALLBACK_IMG_HOSTS)
    | {"." + h for p in _S.PLATFORMS.values() for h in (p.get("img_hosts") or [])}
))
_IMG_MAX_BYTES = 8 * 1024 * 1024


def _img_referer(host):
    if "jd.com" in host or "360buyimg.com" in host:
        return "https://www.jd.com/"
    if "1688.com" in host:
        return "https://www.1688.com/"
    if "amazon.com" in host:
        return "https://www.amazon.com/"
    return "https://s.taobao.com/"


@router.get("/img")
def img(url: str):
    """代取平台商品图；仅允许白名单域名，限制 8MB，避免前端直接外链被防盗链拦成空白。"""
    raw = str(url or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise HTTPException(400, "非法图片地址")
    if not any(host == s.lstrip(".") or host.endswith(s) for s in _IMG_HOST_SUFFIX):
        raise HTTPException(400, "不在平台图片域名白名单内")
    try:
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0 Safari/537.36"),
            "Referer": _img_referer(host),
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        if curl_requests is not None:
            # curl_cffi 的 TLS/HTTP2 指纹更接近真实浏览器，和 Scrapling 的 Fetcher 同一层思路；
            # 这里只用于商品图代取，搜索仍需 Playwright 跑淘宝的 JS 上传流程。
            r = curl_requests.get(raw, timeout=15, stream=True, allow_redirects=False,
                                  impersonate="chrome", headers=headers)
        else:
            r = requests.get(raw, timeout=15, stream=True, allow_redirects=False, headers=headers)
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(502, "图片拉取失败：%s" % str(e)[:80])
    ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if r.status_code != 200 or not ctype.startswith("image/"):
        r.close()
        raise HTTPException(404, "图片不可用（HTTP %s）" % r.status_code)
    chunks, total = [], 0
    try:
        for chunk in r.iter_content(64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > _IMG_MAX_BYTES:
                raise HTTPException(413, "图片超过 8MB")
            chunks.append(chunk)
    finally:
        r.close()
    return Response(content=b"".join(chunks), media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400"})
