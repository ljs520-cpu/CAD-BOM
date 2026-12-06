# -*- coding: utf-8 -*-
"""在 PyInstaller 冻结进程内执行临时 runner 脚本。

背景
----
`biz_brep_build` / `biz_assembly_diagram` 原先把 CadQuery runner 写成临时
`.py`，再用 `subprocess.Popen([sys.executable, script, ...])` 启动。开发机上
`sys.executable` 是 venv 的 python.exe，没问题；冻结成 exe 后 `sys.executable`
是 `CAD_BOM_Server.exe` 本身，再传 `.py` 参数只会重复启动服务，runner 不会执行。

冻结模式下没有可用的 Python 解释器，因此由当前 exe 重新启动一个专用 worker，
worker 内用 `runpy` 执行同一份 runner。父进程可终止 worker，脚本本身仍复用
已有 AST 白名单和固定产物校验逻辑。
"""
from __future__ import annotations

import contextlib
import io
import os
import runpy
import subprocess
import sys
import threading
import time
import traceback

_RUN_LOCK = threading.Lock()
_WORKER_FLAG = "--cad-runner-worker"


def run_script(script_path: str, argv=None, cwd: str | None = None):
    """执行 runner 脚本，返回 (stdout+stderr 文本, 退出码)。

    仅在 `sys.frozen` 时使用；正常源码运行仍走 subprocess，保留超时/取消能力。
    OCP/CadQuery 在同一个服务进程里不是线程安全的，冻结模式下串行执行。
    """
    with _RUN_LOCK:
        return _run_script(script_path, argv, cwd)


def run_script_isolated(script_path: str, argv=None, cwd: str | None = None,
                        timeout: float = 180, cancel=None):
    with _RUN_LOCK:
        return _run_script_isolated(script_path, argv, cwd, timeout, cancel)


def _run_script_isolated(script_path: str, argv=None, cwd: str | None = None,
                         timeout: float = 180, cancel=None):
    """Run a runner in a killable process and return ``(output, exit_code)``.

    Frozen applications cannot invoke a separate Python interpreter by using
    ``sys.executable script.py``.  They launch this executable again with a
    private worker flag; ``web_gui.py`` dispatches that flag before importing
    the web server.  Source checkouts use ``python -m`` so this helper is also
    testable without a built executable.
    """
    if getattr(sys, "frozen", False):
        command = [sys.executable, _WORKER_FLAG, str(script_path)]
    else:
        command = [sys.executable, "-m", "frontend.runner_exec", _WORKER_FLAG,
                   str(script_path)]
    command.extend(str(value) for value in (argv or []))
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONPATH", None)
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            cwd=cwd, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        return "%s: %s" % (type(exc).__name__, exc), 1

    started = time.monotonic()
    while process.poll() is None:
        if cancel is not None and cancel.is_set():
            process.kill()
            process.wait(timeout=5)
            return "", 125
        if timeout is not None and time.monotonic() - started > max(0.0, float(timeout)):
            process.kill()
            process.wait(timeout=5)
            return "", 124
        time.sleep(0.05)
    output = process.stdout.read() if process.stdout else b""
    return (output or b"").decode("utf-8", "replace"), int(process.returncode or 0)


def worker_main(argv=None):
    """Private executable entry point used by :func:`run_script_isolated`."""
    args = list(argv if argv is not None else sys.argv[1:])
    if not args or args[0] != _WORKER_FLAG or len(args) < 2:
        return 2
    text, code = run_script(args[1], args[2:], cwd=os.getcwd())
    sys.stdout.write(text)
    return code


def _run_script(script_path: str, argv=None, cwd: str | None = None):
    old_argv = list(sys.argv)
    old_cwd = os.getcwd()
    buf = io.StringIO()
    code = 0
    try:
        if cwd:
            os.chdir(cwd)
        sys.argv = [str(script_path)] + [str(x) for x in (argv or [])]
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                runpy.run_path(str(script_path), run_name="__main__")
            except SystemExit as exc:
                try:
                    code = int(exc.code or 0)
                except Exception:                                # noqa: BLE001
                    code = 1
            except BaseException:                                # noqa: BLE001
                traceback.print_exc()
                code = 1
    finally:
        sys.argv = old_argv
        try:
            os.chdir(old_cwd)
        except OSError:
            pass
    return buf.getvalue(), code


if __name__ == "__main__":
    raise SystemExit(worker_main())
