# -*- coding: utf-8 -*-
"""CAD→BOM 服务器部署包打包脚本（可复现）。

打包内容 = 部署必需的最小集合：
  · 运行时代码：backend/ business_logic/ common/ frontend/ docs/ web/
  · 入口：web_gui.py run_server.py start_server.bat
  · 配置模板：deploy/config/*.example.json（不含任何真实密钥）
  · SQL：deploy/sql/01_create_tables.sql（已验证幂等）
  · 工具：deploy/tools/*.py（自检 / 导出 / 打包 / 建库）
  · 外部程序：libredwg-0.14.8599-win64/（DWG→DXF 必需）
  · 文档：deploy/README.md

明确排除（不属于 CAD→BOM 部署范围）：
  grzsk/（独立知识库应用，自带 kb.db）  debug/（一次性调试件）  导出/（本地产物）
  logs/  .cache/  _ai_cache/  _bak_*/  tests/  .venv/  __pycache__/
  ★ config_db.json / config_storage.json / config_erp.json / config_overlay.json
    原件（含真实密钥与本机绝对路径）—— 只放 deploy/config 下的 .example 模板

用法：
    python deploy/tools/build_dist.py                 # 打包到 dist/
    python deploy/tools/build_dist.py --out D:/tmp    # 指定输出目录
    python deploy/tools/build_dist.py --no-zip        # 只生成目录，不压缩
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))

APP_NAME = "cad_bom_server"
VERSION = "1.0.0"

# 需要打包的代码目录（整目录）
CODE_DIRS = ["backend", "business_logic", "common", "frontend", "docs", "web"]
# 需要打包的根级文件
ROOT_FILES = ["web_gui.py", "run_server.py", "start_server.bat"]
# 需要打包的外部程序目录
BIN_DIRS = ["libredwg-0.14.8599-win64"]
# 部署文档与工具（从 deploy/ 取，但排除 _work/）
DEPLOY_INCLUDE = ["README.md", "requirements-deploy.txt", "config", "sql", "tools"]

EXCLUDE_NAMES = {"__pycache__", ".cache", ".pytest_cache", ".mypy_cache",
                 "_work", ".DS_Store", "node_modules"}
EXCLUDE_SUFFIX = (".pyc", ".pyo", ".pyd", ".log", ".lock", ".tmp", ".bak")


def _skip(name: str) -> bool:
    return name in EXCLUDE_NAMES or name.endswith(EXCLUDE_SUFFIX)


def copy_tree(src: str, dst: str, counter: list[int]) -> None:
    for dp, dn, fn in os.walk(src):
        dn[:] = [d for d in dn if not _skip(d)]
        rel = os.path.relpath(dp, src)
        target_dir = os.path.join(dst, rel) if rel != "." else dst
        os.makedirs(target_dir, exist_ok=True)
        for f in fn:
            if _skip(f):
                continue
            s = os.path.join(dp, f)
            d = os.path.join(target_dir, f)
            shutil.copy2(s, d)
            counter[0] += 1


def copy_file(src: str, dst: str, counter: list[int]) -> None:
    if not os.path.isfile(src):
        print("   ! 跳过（不存在）: %s" % os.path.relpath(src, ROOT))
        return
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(src, dst)
    counter[0] += 1


def build(out_dir: str, make_zip: bool) -> str:
    t0 = time.time()
    stage = os.path.join(out_dir, "%s_%s" % (APP_NAME, VERSION))
    if os.path.isdir(stage):
        shutil.rmtree(stage)
    os.makedirs(stage, exist_ok=True)
    counter = [0]

    print("[1/5] 拷贝代码目录")
    for d in CODE_DIRS:
        src = os.path.join(ROOT, d)
        if os.path.isdir(src):
            copy_tree(src, os.path.join(stage, d), counter)
            print("   ✓ %s" % d)

    print("[2/5] 拷贝根级文件")
    for f in ROOT_FILES:
        copy_file(os.path.join(ROOT, f), os.path.join(stage, f), counter)
        print("   ✓ %s" % f)

    print("[3/5] 拷贝外部程序")
    for d in BIN_DIRS:
        src = os.path.join(ROOT, d)
        if os.path.isdir(src):
            copy_tree(src, os.path.join(stage, d), counter)
            print("   ✓ %s（%.1f MB）" % (d, sum(
                os.path.getsize(os.path.join(dp, f))
                for dp, _, fs in os.walk(src) for f in fs) / 1024 / 1024))

    print("[4/5] 拷贝部署文档与工具")
    dep_src = os.path.join(ROOT, "deploy")
    for item in DEPLOY_INCLUDE:
        src = os.path.join(dep_src, item)
        dst = os.path.join(stage, "deploy", item)
        if os.path.isdir(src):
            copy_tree(src, dst, counter)
        else:
            copy_file(src, dst, counter)
        print("   ✓ deploy/%s" % item)

    # 密钥扫描：包内不得出现真实 api_key / 密码
    print("[5/5] 密钥扫描")
    leaks = scan_secrets(stage)
    if leaks:
        print("   ✗ 发现疑似密钥 %d 处，已中止打包：" % len(leaks))
        for f, ln, txt in leaks[:20]:
            print("      %s:%s  %s" % (f, ln, txt[:60]))
        shutil.rmtree(stage, ignore_errors=True)
        raise SystemExit("打包中止：检测到疑似密钥")
    print("   ✓ 未发现硬编码密钥")

    total = sum(
        os.path.getsize(os.path.join(dp, f))
        for dp, _, fs in os.walk(stage) for f in fs
    )
    print("\n文件数: %d    总大小: %.1f MB" % (counter[0], total / 1024 / 1024))

    if make_zip:
        zpath = os.path.join(out_dir, "%s_%s.zip" % (APP_NAME, VERSION))
        if os.path.exists(zpath):
            os.remove(zpath)
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for dp, dn, fn in os.walk(stage):
                for f in fn:
                    p = os.path.join(dp, f)
                    z.write(p, os.path.relpath(p, out_dir))
        h = hashlib.sha256(open(zpath, "rb").read()).hexdigest()
        print("压缩包: %s  (%.1f MB)" % (zpath, os.path.getsize(zpath) / 1024 / 1024))
        print("SHA256: %s" % h)
        with open(zpath + ".sha256", "w", encoding="utf-8") as f:
            f.write("%s  %s\n" % (h, os.path.basename(zpath)))
        return zpath

    print("目录: %s" % stage)
    return stage


def scan_secrets(root: str) -> list[tuple[str, int, str]]:
    """扫描包内硬编码密钥（api_key / sk-xxx / 密码明文）。

    占位符白名单：x/xxxxx/你的/示例 等明显的示例值不算泄漏，
    否则文档里的 `setx CAD_BOM_VLM_KEY "sk-xxxxxxxxxxxxxxxx"` 会被误报。
    """
    import re
    pats = [
        (r'"api_key"\s*:\s*"(?!")([^"]{12,})"', "api_key 非空"),
        (r"\bsk-[A-Za-z0-9_\-]{16,}\b", "sk- 密钥"),
        (r"\bark-[A-Za-z0-9_\-]{16,}\b", "ark- 密钥"),
        (r'"sa_password"\s*:\s*"([^"]{4,})"', "sa_password 非空"),
    ]
    placeholder = re.compile(r"^(x+|\*+|你的|示例|example|placeholder|changeme|your[_-]?\w*)$",
                             re.I)
    hits = []
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in EXCLUDE_NAMES]
        for f in fn:
            if f.endswith((".py", ".json", ".md", ".txt", ".bat", ".html")):
                p = os.path.join(dp, f)
                try:
                    lines = open(p, encoding="utf-8", errors="replace").read().splitlines()
                except Exception:
                    continue
                for i, ln in enumerate(lines, 1):
                    for pat, desc in pats:
                        for m in re.finditer(pat, ln):
                            val = m.group(1) if m.lastindex else m.group(0)
                            if placeholder.match(val.strip()) or "xxxx" in val.lower():
                                continue
                            hits.append((os.path.relpath(p, root), i,
                                         "%s: %s" % (desc, m.group(0)[:50])))
    return hits


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"))
    ap.add_argument("--no-zip", action="store_true")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    print("=" * 70)
    print("CAD→BOM 部署包打包   源: %s" % ROOT)
    print("=" * 70)
    p = build(a.out, not a.no_zip)
    print("\n完成: %s" % p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
