# -*- coding: utf-8 -*-
"""部署包解压冒烟验证 —— 模拟「拿到 zip 丢到一台干净服务器」的全过程。

步骤：
  1. 解压到临时目录
  2. 核对文件清单（必需文件齐全 / 排除项确实不存在）
  3. 用**项目当前 venv** 跑自检（依赖隔离到目标机才需要重建 venv，
     这里复用是为了验证「代码 + 配置 + SQL + 工具」在干净目录里能正常工作）
  4. 关键 import 冒烟：web_api 能加载、FastAPI app 能实例化
  5. SQL 脚本在临时库建表（复用 verify_sql_script 的逻辑，指向临时目录的脚本）

任一步失败 → 非零退出。
"""
from __future__ import annotations

import os
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
ZIP = os.path.join(ROOT, "dist", "cad_bom_server_1.0.0.zip")

MUST_EXIST = [
    "web_gui.py", "run_server.py", "start_server.bat",
    "backend/web_api.py", "business_logic/biz_cost_quote.py",
    "common/db_seed.py", "common/app_config.py",
    "docs/解析模式说明.py", "docs/__init__.py",
    "web/index.html", "web/vendor",
    "libredwg-0.14.8599-win64/dwg2dxf.exe",
    "deploy/README.md", "deploy/requirements-deploy.txt",
    "deploy/config/config_db.example.json",
    "deploy/config/config_storage.example.json",
    "deploy/config/config_erp.example.json",
    "deploy/config/config_overlay.example.json",
    "deploy/sql/01_create_tables.sql",
    "deploy/tools/check_deploy.py", "deploy/tools/build_dist.py",
]

MUST_NOT_EXIST = [
    "grzsk", "debug", "导出", "logs", ".cache", "_ai_cache",
    ".venv", "tests", "__pycache__",
    "config_app.json", "config_db.json", "config_storage.json",
    "config_erp.json", "config_overlay.json",   # 原件含密钥/本机路径，不进包
    "requirements.txt",                          # 全量依赖（含 3D/gradio），用 deploy 版
]


def step(n: int, msg: str) -> None:
    print("\n[%d] %s" % (n, msg))


def main() -> int:
    if not os.path.isfile(ZIP):
        print("找不到部署包: %s" % ZIP)
        return 1
    tmp = tempfile.mkdtemp(prefix="cadbom_deploy_test_")
    print("临时目录: %s" % tmp)
    try:
        step(1, "解压部署包")
        with zipfile.ZipFile(ZIP) as z:
            z.extractall(tmp)
        entries = os.listdir(tmp)
        print("    解压出 %d 个顶层项: %s" % (len(entries), entries))
        app_dir = os.path.join(tmp, entries[0])
        print("    应用根: %s" % app_dir)

        step(2, "核对文件清单")
        miss = [p for p in MUST_EXIST if not os.path.exists(os.path.join(app_dir, p))]
        extra = [p for p in MUST_NOT_EXIST if os.path.exists(os.path.join(app_dir, p))]
        if miss:
            print("    ✗ 缺少必需文件: %s" % miss)
            return 1
        print("    ✓ %d 个必需文件齐全" % len(MUST_EXIST))
        if extra:
            print("    ✗ 混入了不该打包的内容: %s" % extra)
            return 1
        print("    ✓ %d 个排除项确认不在包内" % len(MUST_NOT_EXIST))

        step(3, "包内不得含真实密钥")
        # 只匹配「看起来像真密钥」的形态：固定前缀 + 长随机串。
        # 不能用开发机的真实密钥片段做字面量（那本身就把密钥写进包了），
        # 改为校验「ark-/sk- 前缀 + ≥24 位 base62 随机串」这一形态。
        import re
        key_re = re.compile(r"\b(?:ark|sk)-[A-Za-z0-9_\-]{24,}\b")
        with zipfile.ZipFile(ZIP) as z:
            bad = []
            for n in z.namelist():
                if n.endswith((".json", ".md", ".py")):
                    try:
                        data = z.read(n).decode("utf-8", "replace")
                    except Exception:
                        continue
                    for m in key_re.finditer(data):
                        # 本文件自身含正则定义，跳过（但仍会记录，若真匹配到别的文件要报）
                        if n.endswith("smoke_test_dist.py"):
                            continue
                        bad.append((n, m.group(0)[:12]))
            if bad:
                print("    ✗ 发现疑似真实密钥: %s" % bad[:10])
                return 1
        print("    ✓ 未发现疑似真实密钥")

        step(4, "按部署文档流程复制配置模板")
        for src, dst in (
            ("deploy/config/config_db.example.json", "config_db.json"),
            ("deploy/config/config_storage.example.json", "config_storage.json"),
            ("deploy/config/config_erp.example.json", "config_erp.json"),
            ("deploy/config/config_overlay.example.json", "config_overlay.json"),
        ):
            s = os.path.join(app_dir, src)
            d = os.path.join(app_dir, dst)
            if not os.path.isfile(s):
                print("    ✗ 模板缺失: %s" % src)
                return 1
            shutil.copy2(s, d)
            print("    ✓ %s → %s" % (src, dst))

        # 模板里的 result_root 是服务器示例路径（如 D:/CAD_BOM_Results），
        # 冒烟环境可能无权限创建 → 改写到临时目录再测，避免把「环境无权限」
        # 误判成「部署包有问题」。
        cfg_path = os.path.join(app_dir, "config_storage.json")
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.setdefault("storage", {})["result_root"] = os.path.join(tmp, "results")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        print("    ✓ result_root 改写到临时目录（模拟服务器可写路径）")

        step(5, "部署自检（在解压目录跑）")
        py = sys.executable
        r = subprocess.run([py, os.path.join(app_dir, "deploy", "tools", "check_deploy.py")],
                           cwd=app_dir, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        tail = [ln for ln in (r.stdout or "").splitlines() if ln.strip()][-6:]
        for ln in tail:
            print("    " + ln)
        if r.returncode != 0:
            print("    ✗ 自检未通过 (exit=%d)" % r.returncode)
            print((r.stdout or "")[-2500:])
            return 1
        print("    ✓ 自检通过")

        step(6, "应用 import 冒烟（FastAPI app 实例化）")
        code = (
            "import os, sys\n"
            "sys.path.insert(0, os.getcwd())\n"
            "import backend.web_api as w\n"
            "app = getattr(w, 'app', None)\n"
            "assert app is not None, 'no app attr'\n"
            "routes = [getattr(r, 'path', '') for r in app.routes]\n"
            "print('APP_OK routes=%d' % len(routes))\n"
            "print('HAS_UPLOAD=%s' % any('upload' in p for p in routes))\n"
        )
        r = subprocess.run([py, "-c", code], cwd=app_dir, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        print("    " + (r.stdout or "").strip().replace("\n", "\n    "))
        if r.returncode != 0:
            print("    ✗ import 冒烟失败")
            print((r.stderr or "")[-2000:])
            return 1
        print("    ✓ 应用可加载")

        step(7, "在临时库执行包内建表脚本")
        verify = os.path.join(app_dir, "deploy", "tools", "verify_sql_script.py")
        # verify 脚本按 ROOT 相对定位 SQL 文件；包内 deploy/ 结构一致，可直接跑
        r = subprocess.run([py, verify], cwd=app_dir, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        out = (r.stdout or "")
        for ln in [x for x in out.splitlines() if x.strip()][-6:]:
            print("    " + ln)
        if r.returncode != 0:
            print("    ✗ 建表脚本验证失败")
            print((r.stderr or "")[-2000:])
            return 1
        print("    ✓ 建表脚本在空库执行通过（幂等）")

        print("\n" + "=" * 66)
        print("✅ 解压冒烟验证全部通过")
        print("=" * 66)
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
