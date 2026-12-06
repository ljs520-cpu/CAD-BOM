# -*- coding: utf-8 -*-
"""stdout 捕获：解析期间把引擎的 print() 按 task_id 路由到前端日志。

从 web_api.py 提取出来，支持多任务并发。
"""
import sys
import threading
import contextlib

from backend.task_manager import _cur_task_id as cur_task_id, _log as task_log


class LogWriter:
    """把解析引擎内部的 print() 诊断实时转发到前端日志。"""
    def __init__(self):
        self._buf = ""
        self._lock = threading.Lock()
    def write(self, s):
        with self._lock:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if line.strip():
                    task_log(line.rstrip())
    def flush(self):
        with self._lock:
            if self._buf.strip():
                task_log(self._buf.rstrip())
                self._buf = ""


# ---------- 进程级 stdout 捕获（按 task_id 路由，支持多任务并发） ----------
_CAP_LOCK = threading.Lock()
_CAP_WRITERS = {}                 # task_id -> LogWriter（活跃捕获）
_CAP_REAL = {"stdout": None}


class RoutingWriter:
    """进程级 stdout 路由写手：按打印线程的 task_id 分流到对应任务日志。

    ★ 2026-11-16（用户实报「解析完没有行」排查卡死）：
      旧实现命中任务 writer 就走 `elif` 早退，引擎 print **只进内存任务日志**、
      永不落盘。服务一重启证据全丢 —— 实测「亚振无锡项目图纸」跑完 7 分 57 秒、
      库里 0 条记录，却查不到 `[cad] 模式识别完成：N 个部件` 这行唯一能定性的日志，
      只能靠猜，排查绕大弯。
      现在：任务日志 + 真实 stdout **双写**，服务用 `-RedirectStandardOutput`
      启动时解析全过程完整落到 logs 文件，重启也不丢。
    """
    def write(self, s):
        tid = cur_task_id()
        with _CAP_LOCK:
            w = _CAP_WRITERS.get(tid) if tid else None
            real = _CAP_REAL["stdout"]
        if w is not None:
            w.write(s)
        # 双写：内存日志照旧给前端，同时落回真实 stdout（→ 启动时的重定向文件）
        if real is not None:
            try:
                real.write(s)
            except Exception:                 # noqa: BLE001  磁盘/管道已断时不阻断解析
                pass
        elif w is None:
            try:
                sys.__stdout__.write(s)
            except Exception:                 # noqa: BLE001
                pass

    def flush(self):
        tid = cur_task_id()
        with _CAP_LOCK:
            w = _CAP_WRITERS.get(tid) if tid else None
            real = _CAP_REAL["stdout"]
        if w is not None:
            w.flush()
        if real is not None:
            try:
                real.flush()
            except Exception:                 # noqa: BLE001
                pass


def capture_stdout():
    """上下文管理器：解析期间把引擎的 print 按 task_id 转发到前端日志（可嵌套/并发）。"""
    @contextlib.contextmanager
    def _cm():
        tid = cur_task_id()
        lw = LogWriter()
        with _CAP_LOCK:
            first = not _CAP_WRITERS
            _CAP_WRITERS[tid] = lw
            if first:
                _CAP_REAL["stdout"] = sys.stdout
                sys.stdout = RoutingWriter()
        try:
            yield
        finally:
            lw.flush()
            with _CAP_LOCK:
                _CAP_WRITERS.pop(tid, None)
                if not _CAP_WRITERS:
                    sys.stdout = _CAP_REAL["stdout"]
                    _CAP_REAL["stdout"] = None
    return _cm()
