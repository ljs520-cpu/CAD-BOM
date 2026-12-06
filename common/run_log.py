# -*- coding: utf-8 -*-
"""统一运行日志 + 数据流转追踪（2026-11-19）。

用户口径
--------
「凡是有数据输出的地方都必须记录日志，日志统一写入 logs 目录；日志需包含输出时间、
处理耗时、输入输出规模、关键数据快照、异常信息；并记录数据流转各阶段的变化
（变更前 / 变更后 / 变化字段 / 变化值），生成便于判断业务正确性的追踪清单或报告。」

产物（全部在 <项目根>/logs/run/ 下）
----------------------------------
    YYYYMMDD_HHMMSS_<kind>_<key>.jsonl   机器可读（每行一个事件 / 一条变更）
    YYYYMMDD_HHMMSS_<kind>_<key>.log     人可读滚动日志（一行一阶段）
    YYYYMMDD_HHMMSS_<kind>_<key>_报告.md  报告由 scripts/bom_trace_report.py 生成

事件字段（JSONL 每行固定带这些键，缺省为 None，保证格式统一）
------------------------------------------------------------
    ts          输出时间（ISO8601，带毫秒、本地时区）
    run_id      本次运行的唯一标识
    seq         事件序号（单调递增，便于定位时序）
    kind        event | change | header | final
    phase       阶段名（cad.analyze / cad.merge / db.persist …）
    status      ok | warn | error | skip
    duration_s  该阶段耗时（秒，保留 3 位）
    in_scale    输入规模（dict，如 {"entities": 66449}）
    out_scale   输出规模（dict，如 {"parts": 23}）
    snapshot    关键数据快照（dict；大对象只存摘要，避免日志膨胀）
    error       异常信息（类型 + 消息 + 截断的堆栈）
    extra       其它结构化信息

变更记录（kind=change）额外带：
    entity      被改对象的稳定键（部件号 / 产品|名称|规格）
    change      added | removed | modified
    field       变化字段（modified 时必有）
    before / after  变化前 / 变化后（值已做 JSON 安全化）

设计约束
--------
· 全程 try/except：日志失败绝不影响解析主链路（写盘异常只打一条 stderr）。
· 无全局可变状态：运行上下文用 ContextVar，线程/协程各自独立；并发解析互不串行。
· 开关：BOM_TRACE=0/off/false 整体关闭（默认开）。
"""

import contextvars
import datetime as _dt
import json
import os
import re
import threading
import time
import traceback

_TRUE_OFF = {"0", "off", "false", "no", "disable", "disabled"}

# 数据行做快照时取的字段（取交集；行里没有的字段不出现，避免每行结构不一致）
_SNAP_FIELDS = (
    "part_no", "product", "name", "spec", "qty", "unit", "material",
    "price", "process", "parent", "drawing_no", "source", "_src",
)

_CUR = contextvars.ContextVar("bom_run_trace", default=None)
_WRITE_LOCK = threading.Lock()
_SAFE_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+")


def enabled():
    """是否写运行日志（BOM_TRACE=0/off/false 关闭）。"""
    return str(os.environ.get("BOM_TRACE", "") or "").strip().lower() not in _TRUE_OFF


def logs_root():
    """运行日志根目录：<项目根>/logs/run（固定，不随 cwd 漂移）。"""
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "logs", "run")


def _safe(text, limit=60):
    s = _SAFE_RE.sub("_", str(text or "").strip())[:limit].strip("_")
    return s or "run"


_SURROGATES = {i: None for i in range(0xD800, 0xE000)}


def _clean_str(s, limit=400):
    """字符串安全化：删孤立代理码位（否则 utf-8 落盘直接抛错）+ 超长截断。"""
    t = str(s).translate(_SURROGATES)
    return t if len(t) <= limit else t[:limit] + "…"


def _json_safe(value, depth=0):
    """把任意值压成 JSON 可写形态：Decimal→str、集合→list、超深/超长截断。"""
    if depth > 4:
        return "<deep>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _clean_str(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        out = [_json_safe(v, depth + 1) for v in items[:50]]
        if len(items) > 50:
            out.append("<共%d项>" % len(items))
        return out
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:40]:
            out[str(k)] = _json_safe(v, depth + 1)
        if len(value) > 40:
            out["<共%d键>"] = len(value)
        return out
    for attr in ("isoformat", "as_tuple", "__float__"):
        try:
            if attr == "__float__":
                return float(value)
            return str(getattr(value, attr)())
        except Exception:                                     # noqa: BLE001
            continue
    return str(value)[:400]


def _row_key(row, occurrence=0):
    """数据行稳定键：优先部件号，其次 名称|规格（不含产品 —— 产品归属是会被改的字段，
    放进键里会让「打标产品」表现为整行增删，掩盖真实变化）。重复行追加序号。"""
    row = row if isinstance(row, dict) else {}
    base = str(row.get("part_no") or "").strip()
    if not base:
        base = "|".join(str(row.get(k) or "").strip() for k in ("name", "spec"))
    base = base or "<空行>"
    return base if not occurrence else "%s#%d" % (base, occurrence)


def snapshot_rows(rows, fields=_SNAP_FIELDS, limit=2000):
    """数据行列表 → {稳定键: {字段: 值}}（同键重复行按出现次序加 #n）。

    limit 只限制参与 diff 的行数（超出部分计入 <省略> 计数），避免日志爆量。
    """
    snap, seen = {}, {}
    rows = list(rows or [])
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        if i >= limit:
            break
        base = _row_key(row)
        n = seen.get(base, 0)
        seen[base] = n + 1
        key = _row_key(row, n) if n else base
        snap[key] = {f: _json_safe(row.get(f)) for f in fields if f in row}
    return snap


def diff_rows(before, after, limit=200):
    """两份快照 → (新增, 删除, 修改列表[(key, field, old, new)])。

    修改只比「两边都有的字段」，新增字段算修改（old=None）。
    """
    b, a = before or {}, after or {}
    added = [k for k in a if k not in b][:limit]
    removed = [k for k in b if k not in a][:limit]
    changed = []
    for key in list(a.keys())[:limit]:
        if key not in b:
            continue
        old, new = b[key], a[key]
        for field in set(old) | set(new):
            ov, nv = old.get(field), new.get(field)
            if ov != nv:
                changed.append((key, field, ov, nv))
                if len(changed) >= limit:
                    return added, removed, changed
    return added, removed, changed


class RunTrace:
    """一次解析运行的日志句柄（线程内有效；事件按 seq 顺序落盘）。"""

    def __init__(self, kind, source, key="", extra=None):
        self.run_id = "%s-%s" % (
            _dt.datetime.now().strftime("%Y%m%d%H%M%S"),
            os.urandom(2).hex())
        self.kind = kind
        self.source = str(source or "")
        self.key = str(key or os.path.splitext(os.path.basename(self.source))[0])
        self.t0 = time.time()
        self.seq = 0
        self.closed = False
        self._snaps = {}
        self._dir = logs_root()
        stem = "%s_%s_%s" % (_dt.datetime.now().strftime("%Y%m%d_%H%M%S"),
                            _safe(kind, 20), _safe(self.key, 40))
        try:
            os.makedirs(self._dir, exist_ok=True)
        except Exception:                                     # noqa: BLE001
            self._dir = ""
        self.jsonl_path = os.path.join(self._dir, stem + ".jsonl") if self._dir else ""
        self.log_path = os.path.join(self._dir, stem + ".log") if self._dir else ""
        self._write("header", phase="run", status="ok",
                    in_scale={"source": self.source},
                    extra=dict({"kind": kind, "key": self.key}, **(extra or {})))

    # ---- 写盘 ----------------------------------------------------------
    def _write(self, kind, **payload):
        if not self.jsonl_path:
            return
        self.seq += 1
        rec = {
            "ts": _dt.datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "seq": self.seq,
            "kind": kind,
            "phase": payload.get("phase"),
            "status": payload.get("status") or "ok",
            "duration_s": (round(float(payload["duration_s"]), 3)
                           if payload.get("duration_s") is not None else None),
            "in_scale": _json_safe(payload.get("in_scale")),
            "out_scale": _json_safe(payload.get("out_scale")),
            "snapshot": _json_safe(payload.get("snapshot")),
            "error": _json_safe(payload.get("error")),
            "extra": _json_safe(payload.get("extra")),
        }
        for k in ("entity", "change", "field", "before", "after"):
            if k in payload:
                rec[k] = _json_safe(payload.get(k))
        try:
            with _WRITE_LOCK:
                with open(self.jsonl_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if kind in ("event", "header", "final"):
                    with open(self.log_path, "a", encoding="utf-8") as f:
                        f.write(self._human(rec) + "\n")
        except Exception as exc:                              # noqa: BLE001
            try:
                import sys
                print("[run_log] 写日志失败（已忽略）：%s: %s"
                      % (type(exc).__name__, exc), file=sys.stderr)
            except Exception:                                 # noqa: BLE001
                pass
        return rec

    @staticmethod
    def _human(rec):
        def _brief(d):
            if not isinstance(d, dict):
                return "-"
            return " ".join("%s=%s" % (k, v) for k, v in list(d.items())[:6])
        ts = str(rec.get("ts") or "")[11:23]
        dur = rec.get("duration_s")
        return "[%s] [%s] %s%s 入:%s 出:%s%s%s" % (
            ts, rec.get("phase"), rec.get("status"),
            (" %.3fs" % dur if dur is not None else ""),
            _brief(rec.get("in_scale")), _brief(rec.get("out_scale")),
            (" 变更:%s" % rec.get("change")) if rec.get("change") else "",
            (" 异常:%s" % str(rec.get("error"))[:160]) if rec.get("error") else "")

    # ---- 对外 API -------------------------------------------------------
    def event(self, phase, status="ok", duration_s=None, ins=None, outs=None,
              snapshot=None, error=None, extra=None):
        """记录一个阶段事件（输入/输出规模 + 快照 + 异常）。"""
        if self.closed:
            return None
        if error is not None and not isinstance(error, str):
            error = "%s: %s" % (type(error).__name__, error)
        return self._write("event", phase=phase, status=status,
                           duration_s=duration_s, in_scale=ins, out_scale=outs,
                           snapshot=snapshot, error=error, extra=extra)

    def warn(self, phase, message, **kw):
        return self.event(phase, status="warn", extra=dict({"message": message}, **(kw or {})))

    def error(self, phase, exc, duration_s=None, ins=None, **kw):
        """异常事件：带类型、消息与最近 5 帧堆栈。"""
        tb = ""
        if hasattr(exc, "__traceback__"):
            tb = "".join(traceback.format_tb(exc.__traceback__)[-5:])[-800:]
        payload = {"type": type(exc).__name__, "message": str(exc)[:400], "traceback": tb}
        return self.event(phase, status="error", duration_s=duration_s, ins=ins,
                          error=payload, **kw)

    def stage(self, phase, rows=None, **kw):
        """带耗时与行快照的阶段记录（供 with 语句使用）。"""
        return _StageCtx(self, phase, rows, kw)

    def snap(self, phase, rows, **kw):
        """只存快照（供后续 diff 用），返回快照对象。"""
        s = snapshot_rows(rows)
        self._snaps[phase] = s
        self.event(phase, outs={"rows": len(list(rows or []))}, snapshot={
            "rows": len(s), "fields": sorted(next(iter(s.values())).keys()) if s else []}, **kw)
        return s

    def diff(self, phase, before_rows, after_rows, note="", limit=None):
        """对比前后两份数据行，逐条写变更（added/removed/modified + 字段变化值）。"""
        if self.closed:
            return {}
        limit = int(limit or os.environ.get("BOM_TRACE_CHANGE_LIMIT") or 200)
        b = snapshot_rows(before_rows)
        a = snapshot_rows(after_rows)
        added, removed, changed = diff_rows(b, a, limit=limit)
        n_b, n_a = len(list(before_rows or [])), len(list(after_rows or []))
        try:
            with _WRITE_LOCK:
                with open(self.jsonl_path, "a", encoding="utf-8") as f:
                    for key in added:
                        self.seq += 1
                        f.write(json.dumps({"ts": _dt.datetime.now().astimezone().isoformat(
                            timespec="milliseconds"), "run_id": self.run_id,
                            "seq": self.seq, "kind": "change", "phase": phase,
                            "status": "ok", "entity": key, "change": "added",
                            "before": None, "after": a[key]}, ensure_ascii=False) + "\n")
                    for key in removed:
                        self.seq += 1
                        f.write(json.dumps({"ts": _dt.datetime.now().astimezone().isoformat(
                            timespec="milliseconds"), "run_id": self.run_id,
                            "seq": self.seq, "kind": "change", "phase": phase,
                            "status": "ok", "entity": key, "change": "removed",
                            "before": b[key], "after": None}, ensure_ascii=False) + "\n")
                    for key, field, ov, nv in changed:
                        self.seq += 1
                        f.write(json.dumps({"ts": _dt.datetime.now().astimezone().isoformat(
                            timespec="milliseconds"), "run_id": self.run_id,
                            "seq": self.seq, "kind": "change", "phase": phase,
                            "status": "ok", "entity": key, "change": "modified",
                            "field": field, "before": ov, "after": nv},
                            ensure_ascii=False) + "\n")
        except Exception:                                     # noqa: BLE001
            pass
        stats = {"before": n_b, "after": n_a, "added": len(added),
                 "removed": len(removed), "modified": len(changed)}
        self.event(phase, outs=stats, extra={"note": note} if note else None)
        return stats

    def close(self, status="ok", **kw):
        """收尾：写 final 事件（总耗时 + 结果规模），之后不再记录。"""
        if self.closed:
            return None
        self.closed = True
        return self._write("final", phase="run.finish", status=status,
                           duration_s=(kw.pop("duration_s", None) or (time.time() - self.t0)),
                           in_scale={"source": self.source, "key": self.key}, **kw)


class _StageCtx:
    """with trace.stage('cad.analyze', rows) as ctx: …"""

    def __init__(self, trace, phase, rows, kw):
        self.trace, self.phase, self.rows, self.kw = trace, phase, rows, kw
        self.t0 = time.time()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        dur = time.time() - self.t0
        if exc is not None:
            self.trace.error(self.phase, exc, duration_s=dur,
                             ins={"rows": len(list(self.rows or [])) if self.rows is not None else None})
            return False                                  # 异常继续上抛，绝不吞
        self.trace.event(self.phase, duration_s=dur,
                         ins={"rows": len(list(self.rows or [])) if self.rows is not None else None},
                         **self.kw)
        return False


class NullTrace:
    """关闭日志开关时的空实现（调用点零判断）。"""

    run_id = ""
    jsonl_path = ""
    log_path = ""
    seq = 0
    closed = True

    def event(self, *a, **k):
        return None

    def warn(self, *a, **k):
        return None

    def error(self, *a, **k):
        return None

    def stage(self, *a, **k):
        return _NullCtx()

    def snap(self, *a, **k):
        return {}

    def diff(self, *a, **k):
        return {}

    def close(self, *a, **k):
        return None


class _NullCtx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_NULL = NullTrace()


# ---- 模块级便捷入口（业务代码只调这些，不直接碰 RunTrace） --------------

def start_run(kind, source, key="", **extra):
    """开始一次运行并绑定到当前上下文；返回 trace（日志关闭时返回 NullTrace）。"""
    if not enabled():
        return _NULL
    try:
        tr = RunTrace(kind, source, key=key, extra=extra)
    except Exception:                                         # noqa: BLE001
        return _NULL
    _CUR.set(tr)
    return tr


def current():
    """当前运行 trace（没有则返回 NullTrace，永不返回 None）。"""
    return _CUR.get() or _NULL


def event(phase, **kw):
    return current().event(phase, **kw)


def warn(phase, message, **kw):
    return current().warn(phase, message, **kw)


def error(phase, exc, **kw):
    return current().error(phase, exc, **kw)


def diff(phase, before_rows, after_rows, note="", limit=None):
    return current().diff(phase, before_rows, after_rows, note=note, limit=limit)


def close(status="ok", **kw):
    return current().close(status, **kw)
