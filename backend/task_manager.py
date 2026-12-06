# -*- coding: utf-8 -*-
"""任务管理：解析任务、3D重建任务的状态注册表、文件锁、进度追踪。

从 web_api.py 提取出来，减少主文件体积。
"""
import os
import uuid
import time
import threading
import contextvars


# ---------- 解析状态（后台线程 + 前端轮询） ----------
# 支持多人并发解析：按 task_id 隔离的任务注册表 + 按文件名加锁（同名才拦）
_TASKS = {}
_FILE_LOCKS = {}
# 文件名锁的「检查 + 注册」必须是原子操作，否则两人同时点同名文件可能都通过检查
_PARSE_LOCK = threading.Lock()
# 用 ContextVar 而非 threading.local，支持线程池里的上下文传播
_thread_task = contextvars.ContextVar("wb_task_id", default=None)


def _cur_task_id():
    return _thread_task.get()


def _task(tid=None):
    return _TASKS.get(tid or _cur_task_id())


def _lock_key(file_path):
    """并发锁的键：图纸名去扩展名、去派生后缀并小写。

    ★ 2026-12-03：原来按完整文件名锁，`x.dwg` 与派生的 `x_lrdwg.dxf` 是两把锁，
      同一张图可以被两个任务同时重解析（互相清缓存、互相覆盖落库）。统一按 key 锁。
    """
    stem = os.path.splitext(os.path.basename(str(file_path or "")))[0].strip().lower()
    if stem.endswith("_lrdwg"):
        stem = stem[:-len("_lrdwg")]
    return stem


def _new_task(file_path, user_code="", user_name=""):
    """注册一个解析任务，返回 task_id；同时建立「图纸 key」锁。"""
    fn = os.path.basename(file_path)
    lk = _lock_key(file_path)
    tid = uuid.uuid4().hex
    _TASKS[tid] = {
        "task_id": tid, "running": True, "key": "", "done_key": "",
        "error": "", "log": [], "cancel": threading.Event(),
        "pct": 0, "stage": "", "started_at": 0.0, "last_tick": time.time(),
        "file": file_path, "filename": fn, "lock_key": lk,
        "user_code": str(user_code or "")[:64], "user_name": str(user_name or "")[:128],
    }
    _FILE_LOCKS[lk] = tid
    _prune_tasks()
    return tid


def _req_user(body, request):
    """取当前登录用户：请求体优先，其次前端全局带的 X-User-* 头。"""
    body = body or {}
    code = str(body.get("user_code") or "").strip()
    name = str(body.get("user_name") or "").strip()
    if request is not None:
        code = code or str(request.headers.get("X-User-Code") or "").strip()
        if not name:
            raw = str(request.headers.get("X-User-Name") or "").strip()
            if raw:
                try:
                    from urllib.parse import unquote
                    name = unquote(raw)
                except Exception:
                    name = raw
    return code[:64], name[:128]


def _prune_tasks(keep=200):
    """清理已完成（running=False）的任务，避免长期运行后内存无限增长。"""
    if len(_TASKS) <= keep:
        return
    _old = sorted(((t["last_tick"], tid) for tid, t in _TASKS.items()
                   if not t["running"]))
    for _, tid in _old[: len(_TASKS) - keep]:
        _TASKS.pop(tid, None)


def _release_file_lock(fn, tid):
    lk = _lock_key(fn)
    if _FILE_LOCKS.get(lk) == tid:
        _FILE_LOCKS.pop(lk, None)


def _new_model3d_task(file_path):
    """注册一个三维重建任务，返回 task_id。"""
    tid = uuid.uuid4().hex
    _TASKS[tid] = {
        "task_id": tid, "running": False, "key": "", "done_key": "",
        "error": "", "log": [], "cancel": threading.Event(),
        "pct": 0, "stage": "", "started_at": 0.0, "last_tick": time.time(),
        "file": file_path, "filename": os.path.basename(file_path),
    }
    return tid


def _set_task(tid):
    """在线程内绑定当前 task_id。"""
    _thread_task.set(tid)


def current_filename():
    """当前任务对应的被解析文件名（无任务上下文时 ''）。"""
    st = _task()
    return (st.get("filename") or "") if st else ""


def _log(line):
    st = _task()
    if not st:
        return
    st["log"].append(str(line))
    st["last_tick"] = time.time()
    # 2026-11-24：过程消息同时按图纸文件落盘（logs/parse/<图纸名>.log），
    # 不只存内存 —— 任务被清理或服务重启后仍可回溯该图纸的解析过程。
    try:
        from common import parse_log as _pl
        _pl.append_line(st.get("filename") or "", line, tag="log")
    except Exception:                                     # noqa: BLE001
        pass


def _progress(pct, stage=""):
    """引擎回调：更新进度百分比与阶段名（同时进日志）。"""
    st = _task()
    if not st:
        return
    pct = max(0, min(100, int(pct)))
    if pct != st["pct"] or stage != st["stage"]:
        st["pct"] = pct
        st["stage"] = stage or st["stage"]
        if stage:
            _log(f"⏳ {pct}% · {stage}")
        st["last_tick"] = time.time()


def _set_error(msg):
    st = _task()
    if st:
        st["error"] = msg


def _get_error():
    st = _task()
    return st["error"] if st else ""
