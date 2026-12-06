# -*- coding: utf-8 -*-
"""
CAD->BOM Web 服务看门狗（端口 8011）
- 启动前释放 8011 端口（杀掉残留监听进程），避免「端口被占」卡死
- 托管 web_gui.py：子进程退出后自动重启（默认 2 秒），防止后端静默死亡导致页面空白
- 时间戳日志写入 web_backend.log，便于排查崩溃
- 单实例锁（web_server.lock）：重复双击 start_server.bat 不会拉起多个看门狗互相打架
用法：python run_server.py   或  双击 start_server.bat
"""
import os, time, signal, subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
# 2026-10-19：日志/锁统一收进 logs/，避免根目录被运行时文件污染
# 2026-10-20：logs 目录与文件名改为读配置（common/app_config.py → config_app.json），
#            此前 5 处日志路径硬编码分散在 run_server/web_api/biz_cost_quote，
#            换机器/换盘要改多个文件。现统一一处配置。
try:
    from common.app_config import logs_dir as _logs_dir, log_path as _log_path
    os.makedirs(_logs_dir(), exist_ok=True)
    LOG = _log_path("web_backend")
    LOCK = _log_path("server_lock")
except Exception:                                   # noqa: BLE001 —— 配置异常时回落原逻辑
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    LOG = os.path.join(HERE, "logs", "web_backend.log")
    LOCK = os.path.join(HERE, "logs", "web_server.lock")
PY = os.path.join(HERE, ".venv", "Scripts", "python.exe")
SCRIPT = os.path.join(HERE, "web_gui.py")
# 端口统一从通用区配置取（与 backend/web_api.py 同源，避免两处硬编码漂移；固定 8011）。
try:
    from common.config_overlay import WEB_PORT as PORT
except Exception:
    PORT = 8011


def log(msg):
    line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    print(line, end="")


def pid_alive(pid):
    """判断 PID 是否还在跑。

    ★ 2026-11-24 修：原来用 `os.kill(pid, 0)`。CPython 在 Windows 上把 os.kill
      实现成 TerminateProcess（只有 CTRL_C/CTRL_BREAK 例外），sig=0 既判断不准、
      又可能误伤目标进程 —— 结果是单实例锁形同虚设：同一台机器并存过两份
      看门狗 + 两份 web_gui，两份定时拉取同时打表，产品/物料两步各卡 300s。
      改用内核句柄 + GetExitCodeProcess(STILL_ACTIVE) 判断，只读不写。
    """
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = wintypes.DWORD()
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        return bool(ok) and code.value == 259               # 259 = STILL_ACTIVE
    except Exception:                                       # noqa: BLE001 非 Windows / 权限不足时保守判断
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def already_running():
    """读锁文件，若看门狗仍存活则本实例退出（防止双重循环）"""
    try:
        with open(LOCK, encoding="utf-8") as f:
            old = int((f.read() or "").strip() or 0)
        if old and pid_alive(old):
            log("看门狗已在运行 (PID=%d)，本实例退出" % old)
            return True
    except Exception:
        pass
    return False


def _endpoint_port(endpoint):
    """从 netstat 本地地址中取精确端口；`8011` 不会匹配 `18011`。"""
    try:
        _host, sep, _port = str(endpoint).rpartition(":")
        return int(_port) if sep else None
    except (TypeError, ValueError):
        return None


def _listening_pids(output, port=None):
    """解析 netstat 输出，返回指定端口上的 LISTENING PID 集合。"""
    port = PORT if port is None else int(port)
    if isinstance(output, bytes):
        output = output.decode("utf-8", "ignore")
    pids = set()
    for line in str(output or "").splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[0].upper() not in ("TCP", "TCPV6"):
            continue
        if "LISTENING" not in fields[-2].upper():
            continue
        if _endpoint_port(fields[1]) != port:
            continue
        try:
            pid = int(fields[-1])
        except ValueError:
            continue
        pids.add(pid)
    return pids


def _process_identity(pid):
    """读取进程可执行路径和命令行；查询失败时抛异常，便于调用方保守放弃。"""
    ps = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "$p=Get-CimInstance Win32_Process -Filter \"ProcessId=%d\" -ErrorAction Stop;"
        "if($null -eq $p){exit 3};"
        "$p | Select-Object ExecutablePath,CommandLine | ConvertTo-Json -Compress"
    ) % int(pid)
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError("进程信息查询失败")
    import json
    return json.loads(proc.stdout.decode("utf-8", "ignore"))


def _is_project_web_gui(pid):
    """仅接受项目 .venv Python 且命令行包含 web_gui.py 的进程。"""
    try:
        info = _process_identity(pid)
        exe = str(info.get("ExecutablePath") or "")
        cmdline = str(info.get("CommandLine") or "")
    except Exception as exc:                                # noqa: BLE001
        log("无法确认端口进程 PID=%s 的归属，保守跳过：%s" % (pid, exc))
        return False
    exe_ok = os.path.normcase(os.path.realpath(exe)) == os.path.normcase(os.path.realpath(PY))
    cmd_ok = "web_gui.py" in os.path.normcase(cmdline)
    return bool(exe_ok and cmd_ok)


def free_port():
    """释放本项目 web_gui.py 占用的端口；返回 True 表示端口可用。"""
    try:
        # 中文 Windows 的 netstat 输出可能含非 UTF-8 字节；这里只解析 ASCII 字段。
        out = subprocess.run(["netstat", "-ano", "-p", "tcp"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=10).stdout
        pids = _listening_pids(out)
    except Exception as exc:                                # noqa: BLE001
        log("无法检查端口 %d 占用，保守停止启动：%s" % (PORT, exc))
        return False
    if not pids:
        return True
    if 0 in pids or os.getpid() in pids:
        log("端口 %d 被系统或当前看门狗自身占用，拒绝结束进程" % PORT)
        return False
    if not all(_is_project_web_gui(pid) for pid in pids):
        log("端口 %d 被非本项目或无法确认归属的进程占用，拒绝清理" % PORT)
        return False
    for pid in sorted(pids):
        try:
            os.kill(pid, signal.SIGTERM)
            log("释放端口 %d，结束旧项目进程 PID=%s" % (PORT, pid))
        except OSError as exc:
            log("结束旧项目进程 PID=%s 失败：%s" % (pid, exc))
            return False
    time.sleep(1)
    return True


def main():
    if already_running():
        return
    if not free_port():
        log("端口 %d 不可用，本实例退出（未写入单实例锁）" % PORT)
        return
    with open(LOCK, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    try:
        log("看门狗启动，开始托管 %s" % os.path.basename(SCRIPT))
        log_file = open(LOG, "a", encoding="utf-8")
        while True:
            log("启动 %s ..." % os.path.basename(SCRIPT))
            p = subprocess.Popen([PY, SCRIPT], cwd=HERE, stdout=log_file, stderr=subprocess.STDOUT)
            rc = p.wait()
            # ★ 2026-11-24（用户实报「为啥超时了」）：子进程以 0 退出通常意味着
            #   「端口已被另一个实例占用，本实例正常让位」（web_api.main 里 _already_running）。
            #   原来无论如何都 2 秒重启 → 两个看门狗互相拉起的循环里，每隔 2 秒就完整
            #   import 一遍后端 + 弹浏览器，主实例被拖慢约 100 倍（模板同步 0.11s→10.24s，
            #   产品/物料各卡 300s）。rc=0 视为正常让位，看门狗一并退出。
            if rc == 0:
                log("web_gui.py 正常退出 code=0（端口已被其它实例占用等），看门狗一并退出，不再空转重启")
                break
            log("web_gui.py 退出 code=%s，2 秒后自动重启" % rc)
            time.sleep(2)
    finally:
        try:
            os.remove(LOCK)
        except (Exception, SystemExit):
            pass


if __name__ == "__main__":
    main()
