# -*- coding: utf-8 -*-
"""按被解析图纸文件归集的过程日志落盘（2026-11-24）。

用户口径
--------
「解析文件的日志，得按文件来保存」：每个被解析图纸的过程消息、worker 打点、
异常堆栈都归档到该图纸名下的日志文件，互不混写、不被下一次解析覆盖；只做后端
落盘，不提供前端查看入口。

产物（<日志根>/parse/ 下）
--------------------------
    <图纸名>.log                 过程消息 + worker 打点（同名追加，按时间顺序累积）
    <图纸名>_parse_traceback.log 解析崩溃完整堆栈
    <图纸名>_provision_gaps_traceback.log  补数据缺口异常堆栈

说明
----
· 纯路径 / 写盘工具，入参为文件名；不依赖 backend，避免循环导入。
· 全程 try/except：落盘失败绝不影响解析主链路。
· 无文件名（服务启动等无任务上下文）时返回空路径，调用方自行回落旧的共享日志。
"""
import os
import re
import time

_SAFE_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+")


def parse_log_dir(create=True):
    """按文件归集的日志目录：<日志根>/parse。"""
    from common.app_config import logs_dir
    d = os.path.join(logs_dir(create=False), "parse")
    if create:
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:                                 # noqa: BLE001
            pass
    return d


def stem_of(filename, limit=60):
    """文件名 → 安全化、去扩展名的稳定键（非法字符替成 _）；空则 ''。"""
    s = os.path.splitext(os.path.basename(str(filename or "")))[0]
    s = _SAFE_RE.sub("_", s.strip())[:limit].strip("_")
    return s


def append_line(filename, line, tag=""):
    """向该图纸的主日志追加一行（带时间戳；tag 为阶段/打点标记，可空）。"""
    stem = stem_of(filename)
    if not stem:
        return ""
    path = os.path.join(parse_log_dir(), stem + ".log")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    prefix = "[%s]" % ts
    if tag:
        prefix += "[%s]" % str(tag)
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (prefix, str(line)))
    except Exception:                                     # noqa: BLE001
        pass
    return path


def traceback_path(filename, name="parse_traceback"):
    """该图纸的堆栈日志路径；无文件名时回落 <name>.log（旧共享路径口径）。"""
    stem = stem_of(filename)
    if not stem:
        return ""
    return os.path.join(parse_log_dir(), "%s_%s.log" % (stem, str(name)))


def write_traceback(filename, tb, name="parse_traceback"):
    """把完整堆栈追加到该图纸的堆栈日志（带时间戳分隔，不覆盖历史证据）。

    返回写入路径；无文件名（无任务上下文）时返回 ""，调用方自行回落共享路径。
    """
    path = traceback_path(filename, name)
    if not path:
        return ""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n===== %s =====\n%s\n" % (ts, str(tb)))
    except Exception:                                     # noqa: BLE001
        pass
    return path


def read_lines(filename, limit=0):
    """读取该图纸的过程日志（纯文本行，按文件顺序）。

    limit>0 时只取末尾 limit 行；解析失败返回空列表，不影响调用方。
    """
    stem = stem_of(filename)
    if not stem:
        return []
    path = os.path.join(parse_log_dir(create=False), stem + ".log")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = [ln.rstrip("\r\n") for ln in f]
    except Exception:                                     # noqa: BLE001
        return []
    if limit and len(lines) > limit:
        lines = lines[-limit:]
    return lines


def latest_session(filename):
    """取该图纸**最后一次**解析会话的原始日志行。

    会话边界由 `[mark] worker start:` 切分；日志按文件追加，最新会话在末尾。
    返回 `{path, lines, started_at, finished_at}`，无日志时 lines 为空。
    """
    lines = read_lines(filename)
    groups = []
    for ln in lines:
        if "[mark] worker start:" in ln:
            groups.append([ln])
        elif groups:
            groups[-1].append(ln)
    if not groups:
        groups = [lines] if lines else []
    finish_groups = [g for g in groups if any("[mark] finally:" in ln for ln in g)]
    sess = (finish_groups or groups)[-1] if (finish_groups or groups) else []
    stem = stem_of(filename)
    path = os.path.join(parse_log_dir(create=False), stem + ".log") if stem else ""
    return {
        "path": path,
        "lines": sess,
        "completed": any("[mark] finally:" in ln for ln in sess),
        "started_at": sess[0][:21].strip("[]") if sess else "",
        "finished_at": sess[-1][:21].strip("[]") if sess else "",
    }
