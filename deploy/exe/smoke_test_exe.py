# -*- coding: utf-8 -*-
"""CAD_BOM_Server.exe 冒烟测试：启动 exe → 探活 → 打几个无 DB 依赖的接口 → 关闭。

用法：
    .venv/Scripts/python.exe deploy/exe/smoke_test_exe.py
"""
import os
import sys
import time
import json
import signal
import subprocess
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))       # .../deploy/exe
ROOT = os.path.dirname(os.path.dirname(HERE))           # 项目根（上溯两级）
# 支持 --dist 指定产物目录（默认 dist，兼容 dist_exe3 这类备用输出）
_DIST = os.path.abspath(os.environ.get("EXE_DIST") or os.path.join(ROOT, "dist"))
EXE = os.path.abspath(os.path.join(_DIST, "CAD_BOM_Server", "CAD_BOM_Server.exe"))
# exe 的端口由 common/config_overlay.py 固定为 8011（2026-11-29 用户口径），
# 不再读 WEB_PORT；此处的 EXE_TEST_PORT 只用于改探活地址，不改变 exe 绑定。
PORT = int(os.environ.get("EXE_TEST_PORT", "8011"))
BASE = "http://127.0.0.1:%d" % PORT

ENDPOINTS = ["/", "/api/overview", "/api/app-config", "/api/parse-modes", "/api/selftest"]


def _get(path, timeout=10):
    url = BASE + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return None, "ERR: %s" % e


def main():
    if not os.path.isfile(EXE):
        print("[FAIL] 找不到 exe：%s" % EXE)
        sys.exit(2)
    env = dict(os.environ)
    env.pop("WEB_PORT", None)      # exe 固定 8011，避免被旧变量误导
    print("[run ] 启动 %s (固定端口 8011，探活端口 %d，cwd=%s)" % (EXE, PORT, os.path.dirname(EXE)))
    proc = subprocess.Popen(
        [EXE], env=env, cwd=os.path.dirname(EXE),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )

    ok = False
    try:
        # 探活
        for i in range(60):  # 最多 ~60s
            code, _ = _get("/")
            if code is not None:
                ok = True
                break
            if proc.poll() is not None:
                out = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
                print("[FAIL] exe 启动即退出。输出：\n%s" % out[-2000:])
                sys.exit(3)
            time.sleep(1)
        if not ok:
            print("[FAIL] %ss 内服务未就绪" % 60)
            sys.exit(4)

        print("[live] 服务已就绪，开始探接口")
        all_ok = True
        for ep in ENDPOINTS:
            code, body = _get(ep)
            head = body[:120].replace("\n", " ")
            print("  %-22s -> %s  %s" % (ep, code, head))
            if code is None or code >= 500:
                all_ok = False
        # 重点检查 app-config 暴露的路径（响应结构：{"ok":true,"config":{...}}）
        code, body = _get("/api/app-config")
        if code == 200:
            try:
                j = json.loads(body)
                inner = j.get("config") or j
                st = inner.get("storage") or {}
                print("[cfg ] config_file_exists = %s" % inner.get("config_file_exists"))
                print("[cfg ] storage.result_root = %s" % st.get("result_root"))
                print("[cfg ] db = %s" % (inner.get("db") or {}).get("database"))
                # 版本号是「这份 exe 到底是哪次代码」的唯一硬证据（首页不显示版本）
                print("[ver ] version = %s" % (j.get("version") or inner.get("version")))
                if not str(st.get("result_root") or "").startswith(os.path.dirname(EXE)):
                    print("[WARN] result_root 不在 exe 同级目录，便携版配置可能未生效")
            except Exception:  # noqa: BLE001
                pass
        print("[done] 接口冒烟 %s" % ("通过" if all_ok else "存在异常"))
        sys.exit(0 if all_ok else 5)
    finally:
        print("[stop] 关闭 exe (pid=%s)" % proc.pid)
        try:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_C_EVENT)
            else:
                proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            proc.kill()


if __name__ == "__main__":
    main()
