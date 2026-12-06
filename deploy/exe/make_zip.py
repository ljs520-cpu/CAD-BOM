# -*- coding: utf-8 -*-
"""make_zip —— 用 Python zipfile 打全量发布包（替代 Compress-Archive）。

为什么不用 PowerShell Compress-Archive：2026-10-21 实测它对 4,828 文件的
单目录包只压出 2,303 条 —— **根目录文件（exe/schema.sql/config_*.json）全部
静默丢失**，且无任何报错。zipfile 逐文件 write，行为确定。

用法：
    python deploy/exe/make_zip.py <源目录> <目标zip>
例（与 build_exe.bat 步骤 3/4 等价）：
    .venv\\Scripts\\python.exe deploy/exe/make_zip.py dist/CAD_BOM_Server dist/CAD_BOM_Server.zip

注意：目标 zip 先写 <目标>.new，成功后原子改名覆盖 —— 绝不先删旧包。
"""
import os
import sys
import zipfile


def make_zip(src: str, dst: str) -> int:
    src = os.path.abspath(src)
    dst = os.path.abspath(dst)
    if not os.path.isdir(src):
        print("[错误] 源目录不存在：%s" % src)
        return 2
    tmp = dst + ".new"
    n_files = 0
    n_dirs = 0
    skipped = []
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6,
                         allowZip64=True) as z:
        for root, dirs, files in os.walk(src):
            # 空目录也写条目，保持解压后目录结构完整
            for d in dirs:
                dp = os.path.join(root, d)
                if not os.listdir(dp):
                    z.write(dp, os.path.relpath(dp, src).replace("\\", "/") + "/")
                    n_dirs += 1
            for fn in files:
                p = os.path.join(root, fn)
                arc = os.path.relpath(p, src).replace("\\", "/")
                try:
                    z.write(p, arc)
                    n_files += 1
                except OSError as e:
                    skipped.append("%s: %s" % (arc, e))
    os.replace(tmp, dst)          # 原子覆盖（同盘 rename，不经删除）
    print("[OK] %s  文件 %d + 空目录 %d  ->  %.1f MB"
          % (dst, n_files, n_dirs, os.path.getsize(dst) / 1048576))
    if skipped:
        print("[警告] 跳过 %d 个（被占用/权限）：" % len(skipped))
        for s in skipped[:20]:
            print("  ", s)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(make_zip(sys.argv[1], sys.argv[2]))
