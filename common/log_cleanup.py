# -*- coding: utf-8 -*-
"""日志保留与清理（2026-12-01）。

用户口径：「日志支持自动清除和手工清除日志」。

范围
----
只清理**历史归档**，不碰正在写入的共享日志：
  · logs/run/**        解析运行日志（.jsonl / .log / _报告.md）
  · logs/parse/**      解析过程日志
  · logs/*.out.log / *.err.log、web_8011_restart.*.log  服务重启归档
始终保留：
  · web_backend.log / web_backend.err / api_errors.log / parse_match.log
  · *.lock / 状态文件 / 本模块的清理标记

自动清理
--------
默认保留 14 天；归档总量超过 100 MB 时从最旧的开始删到上限内。
服务启动时检查一次，之后每 6 小时检查；同一自然日只自动跑一次。
策略来自 common.app_config 的 logs.auto_clean / retention_days / max_total_mb。

手工清理
--------
manual=True：删掉全部历史归档（最近 5 分钟内仍在写的文件跳过），
供页面「运行日志」右上角「清空日志」使用。
"""

import json
import threading
import time
from pathlib import Path

DEFAULT_RETENTION_DAYS = 14
DEFAULT_MAX_TOTAL_MB = 100
AUTO_INTERVAL_SEC = 6 * 60 * 60
PROTECT_RECENT_SEC = 5 * 60
MARKER_NAME = ".log_cleanup.json"

# 这些文件由日志 handler / 看门狗持有，删除会让当前进程写日志失败。
PROTECTED_NAMES = {
    "web_backend.log",
    "web_backend.err",
    "api_errors.log",
    "parse_match.log",
    "web_server.lock",
}


def _logs_root(create=False):
    """日志根目录；优先走部署配置，失败时回落到项目根/logs。"""
    try:
        from common.app_config import logs_dir
        return Path(logs_dir(create=create))
    except Exception:                                    # noqa: BLE001
        here = Path(__file__).resolve().parent.parent
        p = here / "logs"
        if create:
            p.mkdir(parents=True, exist_ok=True)
        return p


def _policy():
    """读当前日志清理策略；配置坏了也给安全默认，不影响服务。"""
    auto_clean = True
    retention_days = DEFAULT_RETENTION_DAYS
    max_total_mb = DEFAULT_MAX_TOTAL_MB
    try:
        from common.app_config import load_app_config
        lg = (load_app_config() or {}).get("logs") or {}
        auto_clean = bool(lg.get("auto_clean", True))
        retention_days = int(lg.get("retention_days", DEFAULT_RETENTION_DAYS) or DEFAULT_RETENTION_DAYS)
        max_total_mb = int(lg.get("max_total_mb", DEFAULT_MAX_TOTAL_MB) or DEFAULT_MAX_TOTAL_MB)
    except Exception:                                    # noqa: BLE001
        pass
    retention_days = max(1, retention_days)
    max_total_mb = max(1, max_total_mb)
    return {
        "auto_clean": auto_clean,
        "retention_days": retention_days,
        "max_total_mb": max_total_mb,
        "protected": sorted(PROTECTED_NAMES),
    }


def _is_protected(path):
    name = path.name.lower()
    if name in PROTECTED_NAMES or name.startswith("."):
        return True
    if name.endswith(".lock"):
        return True
    return False


def _archive_files(root):
    """列出允许清理的历史归档文件。

    只收 logs/run、logs/parse 和 logs 根下明确属于“重启/启动归档”的
    *.out.log / *.err.log；共享错误日志在 _is_protected 里排除。
    """
    files = []
    for sub in ("run", "parse"):
        d = root / sub
        if not d.is_dir():
            continue
        try:
            for p in d.rglob("*"):
                if p.is_file() and not _is_protected(p):
                    files.append(p)
        except OSError:
            continue
    if root.is_dir():
        try:
            for p in root.glob("*.log"):
                name = p.name.lower()
                if name.endswith((".out.log", ".err.log")) and not _is_protected(p):
                    files.append(p)
        except OSError:
            pass
        try:
            for p in root.glob("*.err.log"):
                if p.is_file() and not _is_protected(p):
                    files.append(p)
        except OSError:
            pass
        # 兼容 web_8011_restart.out.log / .err.log 之外的点分文件名
        try:
            for p in root.glob("web_8011_restart*"):
                if p.is_file() and p.suffix.lower() in (".log", ".err") and not _is_protected(p):
                    files.append(p)
        except OSError:
            pass
    # 去重并保持稳定顺序
    seen = set()
    uniq = []
    for p in files:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def _file_stat(p):
    try:
        st = p.stat()
        return st.st_size, st.st_mtime
    except OSError:
        return 0, 0


def _safe_unlink(p, now, protect_recent=True):
    """删单个文件；最近仍在写的、被占用的都跳过，不阻断整轮清理。"""
    size, mtime = _file_stat(p)
    if protect_recent and now - mtime < PROTECT_RECENT_SEC:
        return 0, "recent"
    try:
        p.unlink()
        return size, ""
    except FileNotFoundError:
        return 0, "missing"
    except PermissionError:
        return 0, "locked"
    except OSError as e:
        return 0, "err:%s" % (type(e).__name__,)


def summary():
    """日志体积快照（后端统计，前端只渲染）。"""
    root = _logs_root(create=False)
    policy = _policy()
    files = _archive_files(root)
    archive_bytes = 0
    archive_count = 0
    for p in files:
        size, _ = _file_stat(p)
        archive_bytes += size
        archive_count += 1
    total_bytes = 0
    total_count = 0
    largest = []
    if root.is_dir():
        try:
            all_files = [p for p in root.rglob("*") if p.is_file()]
        except OSError:
            all_files = []
        for p in all_files:
            size, mtime = _file_stat(p)
            total_bytes += size
            total_count += 1
            largest.append({"name": str(p.relative_to(root)).replace("\\", "/"),
                            "bytes": size, "mtime": mtime})
    largest.sort(key=lambda x: x["bytes"], reverse=True)
    marker = root / MARKER_NAME
    last_auto = {}
    try:
        if marker.is_file():
            last_auto = json.loads(marker.read_text(encoding="utf-8")) or {}
    except Exception:                                    # noqa: BLE001
        last_auto = {}
    return {
        "ok": True,
        "logs_dir": str(root),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "file_count": total_count,
        "archive_bytes": archive_bytes,
        "archive_mb": round(archive_bytes / (1024 * 1024), 2),
        "archive_count": archive_count,
        "largest": largest[:8],
        "policy": policy,
        "last_auto": last_auto,
    }


def cleanup(manual=False, now=None):
    """清历史归档。

    manual=True 清全部可删归档；False 按保留天数/总量策略清。
    返回删除文件数、释放字节、跳过原因，供接口与页面提示。
    """
    now = time.time() if now is None else float(now)
    root = _logs_root(create=False)
    policy = _policy()
    files = _archive_files(root)
    if not files:
        return {"ok": True, "deleted": 0, "bytes": 0, "skipped": {},
                "manual": bool(manual), "policy": policy, "logs_dir": str(root)}

    deleted = 0
    freed = 0
    skipped = {}
    cutoff = now - policy["retention_days"] * 86400

    for p in files:
        size, mtime = _file_stat(p)
        # 自动模式只删超过保留期的；手工模式全删，但都保护最近 5 分钟在写的文件
        if not manual and mtime >= cutoff:
            continue
        freed_size, reason = _safe_unlink(p, now, protect_recent=True)
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
        else:
            deleted += 1
            freed += freed_size

    # 自动模式：总量仍超上限时，继续从最旧的开始删
    if not manual:
        remaining = []
        for p in _archive_files(root):
            size, mtime = _file_stat(p)
            remaining.append((mtime, size, p))
        remaining.sort(key=lambda x: x[0])
        total = sum(x[1] for x in remaining)
        cap = policy["max_total_mb"] * 1024 * 1024
        for mtime, size, p in remaining:
            if total <= cap:
                break
            if now - mtime < PROTECT_RECENT_SEC:
                continue
            freed_size, reason = _safe_unlink(p, now, protect_recent=True)
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            deleted += 1
            freed += freed_size
            total -= freed_size

    # 顺手删空目录（不删 run/parse 根，避免运行日志下一次写入找不到目录）
    for sub in ("run", "parse"):
        d = root / sub
        if not d.is_dir():
            continue
        try:
            for child in sorted(d.rglob("*"), key=lambda x: len(x.parts), reverse=True):
                if child.is_dir():
                    try:
                        child.rmdir()
                    except OSError:
                        pass
        except OSError:
            pass

    return {"ok": True, "deleted": deleted, "bytes": freed,
            "mb": round(freed / (1024 * 1024), 2),
            "skipped": skipped, "manual": bool(manual),
            "policy": policy, "logs_dir": str(root)}


def _marker_path():
    return _logs_root(create=True) / MARKER_NAME


def _last_auto_date():
    try:
        p = _marker_path()
        if not p.is_file():
            return ""
        data = json.loads(p.read_text(encoding="utf-8")) or {}
        return str(data.get("date") or "")
    except Exception:                                    # noqa: BLE001
        return ""


def auto_cleanup_if_due(force=False):
    """每个自然日最多自动清一次；force=True 供测试/手动触发。"""
    policy = _policy()
    if not policy["auto_clean"] and not force:
        return {"ok": True, "skipped": "auto_clean=false"}
    today = time.strftime("%Y-%m-%d", time.localtime())
    if not force and _last_auto_date() == today:
        return {"ok": True, "skipped": "already_ran_today", "date": today}
    result = cleanup(manual=False)
    result["date"] = today
    result["auto"] = True
    try:
        _marker_path().write_text(json.dumps({
            "date": today,
            "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "deleted": result.get("deleted", 0),
            "mb": result.get("mb", 0),
            "skipped": result.get("skipped", {}),
            "policy": policy,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:                                    # noqa: BLE001
        pass
    return result


_thread = None
_stop = threading.Event()


def start_background():
    """幂等启动：启动时检查一次，之后每 6 小时检查一次。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return _thread
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="log-auto-clean", daemon=True)
    _thread.start()
    return _thread


def _loop():
    try:
        auto_cleanup_if_due()
    except Exception as e:                                # noqa: BLE001
        print("[日志清理] 启动检查失败（不影响服务）：%s: %s" % (type(e).__name__, e), flush=True)
    while not _stop.wait(AUTO_INTERVAL_SEC):
        try:
            auto_cleanup_if_due()
        except Exception as e:                            # noqa: BLE001
            print("[日志清理] 定时检查失败（不影响服务）：%s: %s" % (type(e).__name__, e), flush=True)


def stop_background():
    _stop.set()
